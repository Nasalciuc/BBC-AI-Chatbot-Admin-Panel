//! The ClickHouse sink against a stand-in server on this machine: a lookup's answer cut on the way (status 200, then
//! the connection closes before the body ends) is an error, never fewer rows found; and a batch lookup names each row
//! by its own copy (CodeRabbit #321).

use std::sync::{Arc, Mutex};

use bbc_core::Row;
use bbc_engine::config::Config;
use bbc_engine::sink::{ClickHouse, LOOKUP_IDS, Sink, batch_lookup};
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

/// Reads one request whole (its head, then the body its Content-Length gives), so the answer is read, not reset; its
/// body.
async fn read_request(conn: &mut TcpStream) -> String {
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
            return String::from_utf8_lossy(&seen[end + 4..end + 4 + length]).into_owned();
        }
    }
}

/// A server that answers its requests with `answers`, one connection each, in order.
async fn server(answers: Vec<String>) -> ClickHouse {
    server_heard(answers).await.0
}

/// As `server`, and the bodies of the requests it read, in order.
async fn server_heard(answers: Vec<String>) -> (ClickHouse, Arc<Mutex<Vec<String>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let heard = Arc::new(Mutex::new(Vec::new()));
    let log = heard.clone();
    tokio::spawn(async move {
        for answer in answers {
            let (mut conn, _) = listener.accept().await.unwrap();
            let body = read_request(&mut conn).await;
            log.lock().unwrap().push(body);
            conn.write_all(answer.as_bytes()).await.unwrap();
            let _ = conn.shutdown().await;
        }
    });
    (ClickHouse::new(&Config { clickhouse_url: url, ..Config::for_tests() }).unwrap(), heard)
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

#[test]
fn a_batch_lookup_names_each_row_by_its_own_copy() {
    // CodeRabbit #321: a row is found by its id with the ts and lag_ms it came with, so a copy of the same event that
    // an earlier request brought, at another time, is not taken for it: the file's text, on the engine's table, the
    // rows' times its bounds. Control: a row whose id or ts the checks never give stays out of the text, and with no
    // other row there is nothing to ask.
    let mut late = row(2);
    late.ts = "2026-12-08 10:00:01.250".into();
    late.lag_ms = 86_400_500;
    let mut odd_ts = row(3);
    odd_ts.ts = "2026-12-08 10:00:02.000') OR 1 = 1 --".into();
    let mut odd_id = row(4);
    odd_id.event_id = "not-an-id".into();
    let (sql, oldest, newest) = batch_lookup("bbc.other", &[row(1), late, odd_ts.clone(), odd_id.clone()]).unwrap();
    let copies =
        format!("(('{}', '2026-12-08 10:00:00.000', 0), ('{}', '2026-12-08 10:00:01.250', 86400500))", id(1), id(2));
    assert!(sql.contains(&format!("(event_id, ts, lag_ms) IN {copies}")), "{sql}");
    assert!(sql.contains("FROM bbc.other") && !sql.contains("bbc.events") && !sql.contains("COPIES"), "{sql}");
    assert!(!sql.contains("--") && !sql.contains("OR 1 = 1") && !sql.contains("not-an-id"), "{sql}");
    assert_eq!((oldest.as_str(), newest.as_str()), ("2026-12-08 10:00:00.000", "2026-12-08 10:00:01.250"));
    assert_eq!(batch_lookup("bbc.other", &[odd_ts, odd_id]), None);
}

#[tokio::test]
async fn a_batch_lookup_sends_the_file_s_query_part_by_part() {
    // 1,001 rows: two parts, each asked with the query batch_lookup gives for its rows, the one the CI job runs
    // against the server.
    let rows: Vec<Row> = (1..=LOOKUP_IDS + 1).map(row).collect();
    let (sink, heard) = server_heard(vec![answer("", false), answer("", false)]).await;
    assert!(sink.existing(&rows).await.unwrap().is_empty());
    let want: Vec<String> = rows.chunks(LOOKUP_IDS).map(|part| batch_lookup("bbc.events", part).unwrap().0).collect();
    assert_eq!(*heard.lock().unwrap(), want);
}

#[tokio::test]
async fn an_insert_is_confirmed_only_by_a_whole_empty_answer() {
    // CodeRabbit #321: ClickHouse can write an error after the 200 it has sent, and an answer can be cut on the way:
    // the INSERT is then not confirmed, and the batch waits for its retry, whose lookup knows whether it landed.
    // Control: a whole 200 with no text confirms it.
    let error = "Code: 241. DB::Exception: Memory limit exceeded. (MEMORY_LIMIT_EXCEEDED)\n";
    for (sent, confirmed) in [(answer("", false), true), (answer(error, false), false), (answer("", true), false)] {
        let sink = server(vec![sent.clone()]).await;
        let got = sink.insert(&[row(1)], "a-token").await;
        assert_eq!(got.is_ok(), confirmed, "{sent:?}: {got:?}");
    }
}
