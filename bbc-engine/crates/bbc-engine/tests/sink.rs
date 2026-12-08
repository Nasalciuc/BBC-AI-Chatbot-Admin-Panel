//! The ClickHouse sink against a stand-in server on this machine: a lookup's answer cut on the way (status 200, then
//! the connection closes before the body ends) is an error, never fewer rows found (CodeRabbit #321).

use bbc_core::Row;
use bbc_engine::config::Config;
use bbc_engine::sink::{ClickHouse, LOOKUP_IDS, Sink};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

fn id(n: usize) -> String {
    format!("0193a9b2-7c3e-7d4f-8a1b-{n:012}")
}

fn row(n: usize) -> Row {
    Row {
        event_id: id(n),
        ts: "2026-12-08 10:00:00.000".into(),
        lag_ms: 0,
        site: "bbc".into(),
        event: "quote_form_submitted",
        category: "money",
        visitor_id: id(0),
        session_id: id(0),
        page: "/".into(),
        pos: String::new(),
        source: String::new(),
        medium: String::new(),
        campaign: String::new(),
        device: "other",
        country: String::new(),
        consent: "granted",
        ab: vec![],
        build: String::new(),
        route_from: String::new(),
        route_to: String::new(),
        cabin: "",
        passengers: 0,
        props: "{}".into(),
    }
}

/// A 200 whose body is `body` whole, or cut: it says 100 bytes more than it sends, then the connection closes.
fn answer(body: &str, cut: bool) -> String {
    let length = body.len() + if cut { 100 } else { 0 };
    format!("HTTP/1.1 200 OK\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n{body}")
}

/// Reads one request whole (its head, then the body its Content-Length gives), so the answer is read, not reset.
async fn read_request(conn: &mut TcpStream) {
    let mut seen = Vec::new();
    let mut chunk = [0u8; 8192];
    loop {
        let n = conn.read(&mut chunk).await.unwrap();
        assert!(n > 0, "the client closed before its request was read");
        seen.extend_from_slice(&chunk[..n]);
        if let Some(end) = seen.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&seen[..end]).to_ascii_lowercase();
            let length: usize =
                head.lines().find_map(|l| l.strip_prefix("content-length:")).map_or(0, |v| v.trim().parse().unwrap());
            while seen.len() < end + 4 + length {
                let n = conn.read(&mut chunk).await.unwrap();
                assert!(n > 0, "the client closed before its body was read");
                seen.extend_from_slice(&chunk[..n]);
            }
            return;
        }
    }
}

/// A server that answers its requests with `answers`, one connection each, in order.
async fn server(answers: Vec<String>) -> ClickHouse {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    tokio::spawn(async move {
        for answer in answers {
            let (mut conn, _) = listener.accept().await.unwrap();
            read_request(&mut conn).await;
            conn.write_all(answer.as_bytes()).await.unwrap();
            let _ = conn.shutdown().await;
        }
    });
    ClickHouse::new(&Config { clickhouse_url: url, ..Config::for_tests() }).unwrap()
}

#[tokio::test]
async fn a_batch_lookup_cut_on_the_way_is_an_error() {
    // 1,001 rows: two lookups. The first answer is whole, the second is cut: the batch must wait, not lose one row.
    let rows: Vec<Row> = (1..=LOOKUP_IDS + 1).map(row).collect();
    let sink =
        server(vec![answer(&format!("{}\n", id(1)), false), answer(&format!("{}\n", id(LOOKUP_IDS + 1)), true)]).await;
    let got = sink.existing(&rows).await;
    assert!(got.as_ref().is_err_and(|e| e.contains("cut")), "{got:?}");
}

#[tokio::test]
async fn control_a_batch_lookup_read_whole_gives_every_row_it_names() {
    let rows: Vec<Row> = (1..=LOOKUP_IDS + 1).map(row).collect();
    let sink =
        server(vec![answer(&format!("{}\n", id(1)), false), answer(&format!("{}\n", id(LOOKUP_IDS + 1)), false)]).await;
    let held = sink.existing(&rows).await.unwrap();
    let want: std::collections::HashSet<u128> =
        [1, LOOKUP_IDS + 1].iter().map(|n| uuid::Uuid::parse_str(&id(*n)).unwrap().as_u128()).collect();
    assert_eq!(held, want);
}

#[tokio::test]
async fn a_money_lookup_cut_on_the_way_is_an_error() {
    let sink = server(vec![answer("1\n", true)]).await;
    let got = sink.exists(&row(1)).await;
    assert!(got.as_ref().is_err_and(|e| e.contains("cut")), "{got:?}");
    let sink = server(vec![answer("1\n", false)]).await;
    assert_eq!(sink.exists(&row(1)).await, Ok(true));
}
