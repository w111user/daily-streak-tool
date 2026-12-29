use daily_streak_engine::ipc::{IpcRequest, IpcServer};
use daily_streak_engine::session::Session;
use daily_streak_engine::types::{ws_error_codes, EngineError};
use daily_streak_engine::websocket::{
    build_video_card_frame, sanitize_gateway_url, VideoCardSendParams, WebSocketSender,
};
use futures_util::StreamExt;
use std::collections::HashMap;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

pub const VALID_SYNTHETIC_TTWID: &str = "1|synthetic_token|1794030104|synthetic_signature";

fn make_test_session(session_id: Option<&str>, ttwid: Option<&str>) -> Session {
    let mut map = HashMap::new();
    if let Some(sid) = session_id {
        map.insert("sessionid".to_string(), sid.to_string());
    }
    if let Some(w) = ttwid {
        let val = if w == "valid_ttwid" {
            VALID_SYNTHETIC_TTWID
        } else {
            w
        };
        map.insert("ttwid".to_string(), val.to_string());
    }
    map.insert("tt_chain_token".to_string(), "sample_token".to_string());
    Session::new(map, None)
}

// -----------------------------------------------------------------------------------------
// 14 REGRESSION TESTS (PHASE 2C.4 REQUIREMENTS)
// -----------------------------------------------------------------------------------------

/// 1. URL contains aid=1459 and fpid=9
#[test]
fn test_regression_01_url_contains_aid_and_fpid() {
    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session);
    let url = ws
        .build_gateway_url()
        .expect("URL construction should succeed");
    assert!(
        url.contains("aid=1459"),
        "URL must contain aid=1459, got: {url}"
    );
    assert!(
        url.contains("fpid=9"),
        "URL must contain fpid=9, got: {url}"
    );
}

/// 2. URL contains the verified access_key
#[test]
fn test_regression_02_url_contains_verified_access_key() {
    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session);
    let url = ws
        .build_gateway_url()
        .expect("URL construction should succeed");
    assert_eq!(
        WebSocketSender::IM_ACCESS_KEY,
        "b9c7f7cbe503ef188d7d37ab871eca38"
    );
    assert!(
        url.contains("access_key=b9c7f7cbe503ef188d7d37ab871eca38"),
        "URL must contain authentic access_key, got: {url}"
    );
}

/// 3. URL contains device_platform=web
#[test]
fn test_regression_03_url_contains_device_platform_web() {
    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session);
    let url = ws
        .build_gateway_url()
        .expect("URL construction should succeed");
    assert!(
        url.contains("device_platform=web"),
        "URL must contain device_platform=web, got: {url}"
    );
}

/// 4. URL contains correctly encoded ttwid
#[test]
fn test_regression_04_url_contains_correctly_encoded_ttwid() {
    let raw_ttwid = "1|synthetic_tok_example|1794030104|synthetic_sig_example";
    let session = make_test_session(Some("valid_sessionid"), Some(raw_ttwid));
    let ws = WebSocketSender::new(&session);
    let url = ws
        .build_gateway_url()
        .expect("URL construction should succeed");

    assert!(
        url.contains("ttwid=1%7Csynthetic_tok_example%7C1794030104%7Csynthetic_sig_example"),
        "URL must contain percent-encoded ttwid pipes, got: {url}"
    );
    assert!(
        !url.contains('|'),
        "URL must not contain raw unescaped pipe characters"
    );
}

/// 5. URL never contains access_token
#[test]
fn test_regression_05_url_never_contains_access_token() {
    let session = make_test_session(Some("secret_sessionid_value"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session);
    let url = ws
        .build_gateway_url()
        .expect("URL construction should succeed");
    assert!(
        !url.contains("access_token"),
        "URL must NEVER contain access_token query parameter, got: {url}"
    );
    assert!(
        !url.contains("secret_sessionid_value"),
        "URL must NEVER substitute sessionid for access_token, got: {url}"
    );
}

/// 6. URL never contains device_id
#[test]
fn test_regression_06_url_never_contains_device_id() {
    let mut session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    session.device_id = Some("7656371827538658836".to_string());
    let ws = WebSocketSender::new(&session);
    let url = ws
        .build_gateway_url()
        .expect("URL construction should succeed");
    assert!(
        !url.contains("device_id"),
        "URL must NEVER contain device_id query parameter, got: {url}"
    );
    assert!(
        !url.contains("7656371827538658836"),
        "URL must not contain device_id value, got: {url}"
    );
}

/// 7. Missing ttwid returns MISSING_SESSION_CONTEXT
#[tokio::test]
async fn test_regression_07_missing_ttwid_returns_missing_session_context() {
    let session = make_test_session(Some("valid_sessionid"), None); // No ttwid
    let ws = WebSocketSender::new(&session);

    let err = ws.build_gateway_url().unwrap_err();
    match err {
        EngineError::MissingSessionContext(msg) => {
            assert!(
                msg.contains("ttwid"),
                "Expected ttwid in error message, got: {msg}"
            );
        }
        other => panic!("Expected MissingSessionContext, got {other:?}"),
    }

    let res = ws.check_handshake().await;
    assert!(!res.success);
    assert_eq!(
        res.error_code.as_deref(),
        Some(ws_error_codes::MISSING_SESSION_CONTEXT)
    );
    assert!(res.error_message.unwrap().contains("ttwid"));
}

/// 8. Exact Sec-WebSocket-Protocol matches the fresh browser capture
#[test]
fn test_regression_08_exact_sec_websocket_protocol_matches_browser_capture() {
    assert_eq!(
        WebSocketSender::SEC_WEBSOCKET_PROTOCOL,
        "binary, base64, pbbp2",
        "Sec-WebSocket-Protocol must match authentic Chromium capture (req_id: 833631.708)"
    );
}

/// 9. Cookie values remain redacted in all logs and returned metadata
#[test]
fn test_regression_09_cookie_values_remain_redacted() {
    let raw = "wss://im-ws-sg.tiktok.com/ws/v2?aid=1459&fpid=9&access_key=b9c7f7cbe503ef188d7d37ab871eca38&device_platform=web&ttwid=1%7Csynthetic_tok_example&sessionid=secret_session_val&secret_token=abc";
    let sanitized = sanitize_gateway_url(raw);
    assert!(!sanitized.contains("secret_session_val"));
    assert!(!sanitized.contains("1%7Csynthetic_tok_example"));
    assert!(!sanitized.contains("abc"));
    assert!(sanitized.contains("ttwid=[REDACTED]"));
    assert!(sanitized.contains("sessionid=[REDACTED]"));
    assert!(sanitized.contains("secret_token=[REDACTED]"));
    assert!(sanitized.contains("aid=1459"));
    assert!(sanitized.contains("access_key=b9c7f7cbe503ef188d7d37ab871eca38"));
    assert!(sanitized.contains("device_platform=web"));
}

/// 10. Handshake request can be constructed without device_id
#[tokio::test]
async fn test_regression_10_handshake_constructed_without_device_id() {
    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    assert!(session.device_id.is_none());
    let ws = WebSocketSender::new(&session);

    let url_result = ws.build_gateway_url();
    assert!(
        url_result.is_ok(),
        "Handshake URL must build without device_id"
    );

    // Also verify check_handshake does not fail for missing device_id
    let ws_custom = ws
        .with_custom_url("ws://10.255.255.1:59999/ws/v2")
        .with_timeout(Duration::from_millis(20));
    let res = ws_custom.check_handshake().await;
    // Should fail with timeout or connection failure, NEVER missing device_id
    assert_ne!(
        res.error_code.as_deref(),
        Some(ws_error_codes::MISSING_SESSION_CONTEXT)
    );
}

/// 11. Video Card serialization still requires device_id
#[tokio::test]
async fn test_regression_11_video_card_serialization_requires_device_id() {
    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session);

    let params = VideoCardSendParams {
        recipient_uid: "6790873866824434689",
        sender_uid: "7560756121511429140",
        conversation_short_id: 7570299085606813972,
        item_id: "7692788440974298375",
        author_uid: "7680477208565941269",
        author_sec_uid: "MS4wLjABAAAA",
        author_name: "Author",
        thumb_url: "https://example.com/thumb.jpg",
        cover_url: "https://example.com/cover.jpg",
        cover_width: None,
        cover_height: None,
    };

    // Calling send_video_card with empty device_id fails immediately before network
    let err = ws.send_video_card(&params, "").await.unwrap_err();
    match err {
        EngineError::MissingSessionContext(msg) => {
            assert!(msg.contains("Missing required 'device_id'"));
        }
        other => panic!("Expected MissingSessionContext for empty device_id, got: {other:?}"),
    }
}

/// 12. Existing Frontier and IM Protobuf regression fixtures remain valid
#[test]
fn test_regression_12_frontier_and_im_protobuf_fixtures_preserve_device_id() {
    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let params = VideoCardSendParams {
        recipient_uid: "6790873866824434689",
        sender_uid: "7560756121511429140",
        conversation_short_id: 7570299085606813972,
        item_id: "7692788440974298375",
        author_uid: "7680477208565941269",
        author_sec_uid: "MS4wLjABAAAA",
        author_name: "Author",
        thumb_url: "https://example.com/thumb.jpg",
        cover_url: "https://example.com/cover.jpg",
        cover_width: None,
        cover_height: None,
    };

    let frame = build_video_card_frame(
        &params,
        &session,
        "7656371827538658836",
        12345,
        "msg-uuid-1",
    )
    .unwrap();
    let wire_bytes = frame.encode();
    assert!(!wire_bytes.is_empty());

    // Verify device_id is preserved in wire bytes
    let device_id_bytes = b"7656371827538658836";
    assert!(
        wire_bytes
            .windows(device_id_bytes.len())
            .any(|w| w == device_id_bytes),
        "device_id must be serialized inside the protobuf envelope"
    );
}

/// 13. HTTP 101 is accepted by the mock handshake server
#[tokio::test]
#[allow(clippy::result_large_err)]
async fn test_regression_13_http_101_accepted_by_mock_server() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();

    let server_task = tokio::spawn(async move {
        let (socket, _) = listener.accept().await.unwrap();
        let callback =
            |req: &tokio_tungstenite::tungstenite::handshake::server::Request,
             mut resp: tokio_tungstenite::tungstenite::handshake::server::Response| {
                // Echo negotiated subprotocol as Frontier does
                if req.headers().contains_key("sec-websocket-protocol") {
                    resp.headers_mut().insert(
                        "Sec-WebSocket-Protocol",
                        tokio_tungstenite::tungstenite::http::HeaderValue::from_static("pbbp2"),
                    );
                }
                Ok(resp)
            };
        let mut ws_stream = tokio_tungstenite::accept_hdr_async(socket, callback)
            .await
            .expect("Server WebSocket handshake accept");

        // Client must cleanly close WITHOUT sending mutation frames
        let next_msg = ws_stream.next().await;
        match next_msg {
            Some(Ok(tokio_tungstenite::tungstenite::protocol::Message::Close(_))) => {}
            Some(Err(tokio_tungstenite::tungstenite::Error::Protocol(_))) => {}
            None => {}
            Some(other) => panic!("Expected clean close or EOF, got: {other:?}"),
        }
    });

    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session)
        .with_custom_url(format!("ws://127.0.0.1:{port}/ws/v2"))
        .with_timeout(Duration::from_secs(2));

    let res = ws.check_handshake().await;
    server_task.await.unwrap();

    assert!(res.success);
    assert_eq!(res.http_status, 101);
    assert_eq!(res.error_code, None);
    assert_eq!(res.error_message, None);
}

/// 14. HTTP 400/417 is classified correctly
#[tokio::test]
async fn test_regression_14_http_400_417_classified_correctly() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();

    let server_task = tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut buf = [0u8; 1024];
        let n = socket.read(&mut buf).await.unwrap();
        assert!(n > 0);

        let req_str = String::from_utf8_lossy(&buf[..n]);
        // Verify Sec-WebSocket-Protocol was sent by the client
        assert!(
            req_str.contains("Sec-WebSocket-Protocol: binary, base64, pbbp2")
                || req_str.contains("sec-websocket-protocol: binary, base64, pbbp2")
        );

        // Send simulated Frontier HTTP 400 Bad Request with handshake-status: 417
        let response = b"HTTP/1.1 400 Bad Request\r\n\
Connection: keep-alive\r\n\
Content-Length: 0\r\n\
Content-Type: text/html; charset=utf-8\r\n\
handshake-msg: authentication failed\r\n\
handshake-options: reconnect-interval=30;\r\n\
handshake-status: 417\r\n\
x-frontier-logid: 02179402921152300000000000000000000ffff0afb5bcd7b63e9\r\n\
\r\n";
        socket.write_all(response).await.unwrap();
    });

    let session = make_test_session(Some("valid_sessionid"), Some("valid_ttwid"));
    let ws = WebSocketSender::new(&session)
        .with_custom_url(format!("ws://127.0.0.1:{port}/ws/v2"))
        .with_timeout(Duration::from_secs(2));

    let res = ws.check_handshake().await;
    server_task.await.unwrap();

    assert!(!res.success);
    assert_eq!(res.http_status, 400);
    assert_eq!(
        res.error_code.as_deref(),
        Some(ws_error_codes::WEBSOCKET_UPGRADE_REJECTED)
    );
    assert!(res.error_message.unwrap().contains("HTTP status 400"));
    assert_eq!(
        res.response_headers
            .get("handshake-status")
            .map(|s| s.as_str()),
        Some("417")
    );
    assert_eq!(
        res.response_headers
            .get("handshake-msg")
            .map(|s| s.as_str()),
        Some("authentication failed")
    );
    assert_eq!(
        res.response_headers
            .get("x-frontier-logid")
            .map(|s| s.as_str()),
        Some("02179402921152300000000000000000000ffff0afb5bcd7b63e9")
    );
}

// -----------------------------------------------------------------------------------------
// IPC HANDSHAKE TESTS
// -----------------------------------------------------------------------------------------

#[tokio::test]
async fn test_ipc_check_ws_missing_session_context() {
    let req = IpcRequest {
        id: 778,
        cmd: "check_ws".to_string(),
        cookies_path: None,
        cookies: None, // Missing both cookies and cookies_path
        target_username: None,
        candidate_uids: None,
        message_type: None,
        video_item_id: None,
        text: None,
        author_name: None,
        author_uid: None,
        author_sec_uid: None,
        video_title: None,
        thumb_url: None,
        cover_url: None,
        cover_width: None,
        cover_height: None,
        conversation_short_id: None,
        device_id: None,
        dry_run: None,
        use_websocket: None,
        ..Default::default()
    };

    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert_eq!(
        resp.error_code.as_deref(),
        Some(ws_error_codes::MISSING_SESSION_CONTEXT)
    );
}

#[tokio::test]
async fn test_ipc_check_ws_succeeds_without_device_id_preflight() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "sample_sessionid".to_string());
    cookies.insert("ttwid".to_string(), VALID_SYNTHETIC_TTWID.to_string());

    let req = IpcRequest {
        id: 779,
        cmd: "check_ws".to_string(),
        cookies_path: None,
        cookies: Some(cookies),
        target_username: None,
        candidate_uids: None,
        message_type: None,
        video_item_id: None,
        text: None,
        author_name: None,
        author_uid: None,
        author_sec_uid: None,
        video_title: None,
        thumb_url: None,
        cover_url: None,
        cover_width: None,
        cover_height: None,
        conversation_short_id: None,
        device_id: None, // No device_id provided
        dry_run: None,
        use_websocket: None,
        ..Default::default()
    };

    let resp = IpcServer::handle_request(req).await;
    // It should reach network attempt (and fail because live network is not available / timeout),
    // but it MUST NOT fail before connect with "Missing required 'device_id'"!
    if !resp.ok {
        assert_ne!(
            resp.error.as_deref(),
            Some("Missing required 'device_id' in IPC request or session context")
        );
    }
}

// -----------------------------------------------------------------------------------------
// TTWID NORMALIZATION & URL SERIALIZATION TESTS (PHASE 2C.6 REQUIREMENTS)
// -----------------------------------------------------------------------------------------

/// Test 15: Pre-encoded ttwid (1%7Ctoken%7Ctimestamp%7Csignature) is normalized and serialized to %7C
#[test]
fn test_regression_15_ttwid_pre_encoded_normalizes_and_serializes_cleanly() {
    let pre_encoded = "1%7Csynthetic_tok%7C1794030104%7Csynthetic_sig";
    let normalized = daily_streak_engine::websocket::normalize_ttwid(pre_encoded).unwrap();
    assert_eq!(normalized, "1|synthetic_tok|1794030104|synthetic_sig");

    let session = make_test_session(Some("valid_sessionid"), Some(pre_encoded));
    let ws = WebSocketSender::new(&session);
    let url_str = ws.build_gateway_url().unwrap();

    assert!(url_str.contains("ttwid=1%7Csynthetic_tok%7C1794030104%7Csynthetic_sig"));
    assert!(
        !url_str.contains("%257C"),
        "URL must never contain %257C double-encoding"
    );
    assert!(
        !url_str.contains('|'),
        "URL must not contain raw unescaped pipe characters"
    );
}

/// Test 16: Raw ttwid (1|token|timestamp|signature) serializes cleanly with %7C
#[test]
fn test_regression_16_ttwid_raw_normalizes_and_serializes_cleanly() {
    let raw = "1|synthetic_tok|1794030104|synthetic_sig";
    let normalized = daily_streak_engine::websocket::normalize_ttwid(raw).unwrap();
    assert_eq!(normalized, "1|synthetic_tok|1794030104|synthetic_sig");

    let session = make_test_session(Some("valid_sessionid"), Some(raw));
    let ws = WebSocketSender::new(&session);
    let url_str = ws.build_gateway_url().unwrap();

    assert!(url_str.contains("ttwid=1%7Csynthetic_tok%7C1794030104%7Csynthetic_sig"));
    assert!(
        !url_str.contains("%257C"),
        "URL must never contain %257C double-encoding"
    );
    assert!(
        !url_str.contains('|'),
        "URL must not contain raw unescaped pipe characters"
    );
}

/// Test 17: Wire query string parsing recovers exactly the four expected components
#[test]
fn test_regression_17_ttwid_query_parsing_recovers_four_components() {
    let raw = "1|tok_part_val|1794030124|sig_part_val";
    let session = make_test_session(Some("valid_sessionid"), Some(raw));
    let ws = WebSocketSender::new(&session);
    let url_str = ws.build_gateway_url().unwrap();

    let parsed_url = url::Url::parse(&url_str).unwrap();
    let query_map: HashMap<_, _> = parsed_url.query_pairs().into_owned().collect();
    let recovered_ttwid = query_map.get("ttwid").expect("ttwid must exist in query");

    let parts: Vec<&str> = recovered_ttwid.split('|').collect();
    assert_eq!(parts.len(), 4, "Must recover 4 pipe-delimited components");
    assert_eq!(parts[0], "1");
    assert_eq!(parts[1], "tok_part_val");
    assert_eq!(parts[2], "1794030124");
    assert_eq!(parts[3], "sig_part_val");
}

/// Test 18: Malformed percent escape sequences are rejected
#[test]
fn test_regression_18_ttwid_malformed_percent_encoding_rejected() {
    // Non-hex digits
    let invalid_hex = "1%ZZtok%7C1794030104%7Csig";
    let err = daily_streak_engine::websocket::normalize_ttwid(invalid_hex).unwrap_err();
    assert!(format!("{err}").contains("Malformed percent-encoding"));

    // Trailing percent
    let trailing_pct = "1%7Ctok%7C1794030104%7Csig%";
    let err2 = daily_streak_engine::websocket::normalize_ttwid(trailing_pct).unwrap_err();
    assert!(format!("{err2}").contains("Malformed percent-encoding"));

    // Incomplete escape
    let incomplete = "1%7Ctok%7C1794030104%7Csig%7";
    let err3 = daily_streak_engine::websocket::normalize_ttwid(incomplete).unwrap_err();
    assert!(format!("{err3}").contains("Malformed percent-encoding"));
}

/// Test 19: Empty or whitespace ttwid returns MISSING_SESSION_CONTEXT
#[test]
fn test_regression_19_ttwid_empty_or_whitespace_rejected() {
    let empty_err = daily_streak_engine::websocket::normalize_ttwid("").unwrap_err();
    assert!(format!("{empty_err}").contains("Missing or empty 'ttwid' cookie"));

    let ws_err = daily_streak_engine::websocket::normalize_ttwid("   ").unwrap_err();
    assert!(format!("{ws_err}").contains("Missing or empty 'ttwid' cookie"));
}

/// Test 20: Structurally invalid ttwid formats (wrong component count, version, or empty part) are rejected
#[test]
fn test_regression_20_ttwid_structurally_invalid_format_rejected() {
    // Only 3 parts
    let three_parts = "1|tok|1794030104";
    let err = daily_streak_engine::websocket::normalize_ttwid(three_parts).unwrap_err();
    assert!(format!("{err}").contains("Structurally invalid 'ttwid' cookie format"));

    // Wrong version (starts with 2 instead of 1)
    let wrong_ver = "2|tok|1794030104|sig";
    let err2 = daily_streak_engine::websocket::normalize_ttwid(wrong_ver).unwrap_err();
    assert!(format!("{err2}").contains("Structurally invalid 'ttwid' cookie format"));

    // Empty component
    let empty_comp = "1||1794030104|sig";
    let err3 = daily_streak_engine::websocket::normalize_ttwid(empty_comp).unwrap_err();
    assert!(format!("{err3}").contains("Structurally invalid 'ttwid' cookie format"));
}
