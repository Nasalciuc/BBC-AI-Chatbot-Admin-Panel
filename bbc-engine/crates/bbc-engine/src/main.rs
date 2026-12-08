//! The engine's process: reads its settings, starts the batch writer and serves /e and /health. On SIGTERM it
//! stops taking events and writes what it holds before it exits.

use std::process::ExitCode;
use std::sync::Arc;

use bbc_engine::config::Config;
use bbc_engine::health::Health;
use bbc_engine::lanes::Lanes;
use bbc_engine::now_ms;
use bbc_engine::routes::{self, App};
use bbc_engine::seen::Seen;
use bbc_engine::sink::ClickHouse;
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
    let lanes = Arc::new(Lanes::new(sink, health.clone(), &cfg, now_ms));
    let (stop, stopped) = tokio::sync::watch::channel(false);
    let writer = tokio::spawn(lanes.clone().run(stopped));
    let port = cfg.port;
    let table = cfg.table.clone();
    let app = Arc::new(App { cfg, health, seen: Seen::new(24), lanes, clock: now_ms });

    // "::" takes IPv4 too, and Railway's private network is IPv6 only.
    let listener = match tokio::net::TcpListener::bind(("::", port)).await {
        Ok(l) => l,
        Err(e) => {
            tracing::error!(error = %e, port, "bbc-engine: the port is not free");
            return ExitCode::from(2);
        }
    };
    tracing::info!(port, table = %table, "bbc-engine: listening");
    if let Err(e) = axum::serve(listener, routes::router(app)).with_graceful_shutdown(stop_signal()).await {
        tracing::error!(error = %e, "bbc-engine: the server stopped");
    }
    let _ = stop.send(true);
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
