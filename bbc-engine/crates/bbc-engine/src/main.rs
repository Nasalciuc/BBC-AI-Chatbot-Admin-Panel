//! The engine's process: reads its settings, starts the batch writer and serves /e and /health. On SIGTERM it
//! stops taking events, answers the requests in flight and writes what it holds, all of it within
//! ENGINE_SHUTDOWN_SECONDS of the signal, then exits (with an error when rows were left unwritten).

use std::future::IntoFuture;
use std::process::ExitCode;
use std::sync::Arc;

use bbc_engine::config::Config;
use bbc_engine::health::Health;
use bbc_engine::lanes::Lanes;
use bbc_engine::now_ms;
use bbc_engine::routes::{self, App};
use bbc_engine::seen::Seen;
use bbc_engine::sink::ClickHouse;
use bbc_engine::withdrawals::Withdrawals;
use tracing_subscriber::EnvFilter;

#[tokio::main]
async fn main() -> ExitCode {
    // One JSON line an event, with its real level: the form Railway reads (as the ClickHouse server's logs).
    tracing_subscriber::fmt()
        .json()
        .flatten_event(true)
        .with_current_span(false)
        .with_env_filter(EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")))
        .init();

    let cfg = match Config::from_env() {
        Ok(cfg) => cfg,
        Err(e) => {
            tracing::error!(error = %e, "bbc-engine: not started");
            return ExitCode::from(2);
        }
    };
    let sink = match ClickHouse::new(&cfg) {
        Ok(sink) => Arc::new(sink),
        Err(e) => {
            tracing::error!(error = %e, "bbc-engine: not started");
            return ExitCode::from(2);
        }
    };
    let health = Arc::new(Health::default());
    let withdrawals = Arc::new(Withdrawals::default());
    let lanes = Arc::new(Lanes::new(sink, health.clone(), withdrawals.clone(), &cfg, now_ms));
    let (stop, stopped) = tokio::sync::watch::channel(None);
    let writer = tokio::spawn(lanes.clone().run(stopped));
    let port = cfg.port;
    let table = cfg.table.clone();
    let budget = cfg.shutdown_drain;
    let closer = lanes.clone();
    let app = Arc::new(App { cfg, health, seen: Seen::new(24), withdrawals, lanes, clock: now_ms });

    // "::" takes IPv4 too, and Railway's private network is IPv6 only.
    let listener = match tokio::net::TcpListener::bind(("::", port)).await {
        Ok(l) => l,
        Err(e) => {
            tracing::error!(error = %e, port, "bbc-engine: the port is not free");
            return ExitCode::from(2);
        }
    };
    tracing::info!(port, table = %table, "bbc-engine: listening");
    let (begin, begun) = tokio::sync::oneshot::channel::<()>();
    let serve = axum::serve(listener, routes::router(app))
        .with_graceful_shutdown(async {
            let _ = begun.await;
        })
        .into_future();
    tokio::pin!(serve);
    // One deadline for the whole stop, from the signal (CodeRabbit #321): Railway gives the process
    // RAILWAY_DEPLOYMENT_DRAINING_SECONDS from the same signal, whatever the server and the writer each take of it.
    let deadline = tokio::select! {
        served = &mut serve => {
            if let Err(e) = served {
                tracing::error!(error = %e, "bbc-engine: the server stopped");
            }
            tokio::time::Instant::now() + budget
        }
        () = stop_signal() => {
            let deadline = tokio::time::Instant::now() + budget;
            let _ = begin.send(());
            // The requests in flight are answered (a lead waits on its INSERT), never past the deadline.
            match tokio::time::timeout_at(deadline, &mut serve).await {
                Ok(Ok(())) => {}
                Ok(Err(e)) => tracing::error!(error = %e, "bbc-engine: the server stopped"),
                Err(_) => tracing::error!("bbc-engine: requests still in flight at the deadline, cut"),
            }
            deadline
        }
    };
    // A request still running past the deadline (its task outlives the server's) may not add a row once the writer
    // has looked: from here the buffer takes none, and what it holds is all there is to write (CodeRabbit #321).
    closer.close();
    let _ = stop.send(Some(deadline));
    match writer.await {
        Ok(Ok(())) => {}
        Ok(Err(e)) => {
            tracing::error!(error = %e, "bbc-engine: stopped with rows not written");
            return ExitCode::FAILURE;
        }
        Err(e) => {
            tracing::error!(error = %e, "bbc-engine: the batch writer did not finish");
            return ExitCode::FAILURE;
        }
    }
    tracing::info!("bbc-engine: stopped");
    ExitCode::SUCCESS
}

async fn stop_signal() {
    let ctrl_c = async {
        if let Err(e) = tokio::signal::ctrl_c().await {
            tracing::error!(error = %e, "ctrl-c not watched");
        }
    };
    #[cfg(unix)]
    let term = async {
        match tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate()) {
            Ok(mut s) => {
                s.recv().await;
            }
            Err(e) => {
                tracing::error!(error = %e, "SIGTERM not watched");
                std::future::pending::<()>().await;
            }
        }
    };
    #[cfg(not(unix))]
    let term = std::future::pending::<()>();
    tokio::select! {
        () = ctrl_c => {}
        () = term => {}
    }
    tracing::info!("bbc-engine: stopping, writing what is buffered");
}
