use daily_streak_engine::ipc::{ClassifiedMessage, IpcRequest, IpcResponse, IpcServer};
use daily_streak_engine::session::Session;
use std::collections::HashMap;

#[test]
fn test_ipc_request_parsing() {
    let raw = r#"{"id": 42, "cmd": "ping"}"#;
    let req: IpcRequest = serde_json::from_str(raw).expect("parse ipc request");
    assert_eq!(req.id, 42);
    assert_eq!(req.cmd, "ping");

    let send_raw = r#"{
        "id": 99,
        "cmd": "send_message",
        "cookies_path": "/tmp/cookies.json",
        "target_username": "huylong276",
        "candidate_uids": ["70123456789"],
        "video_item_id": "7412345678901234567",
        "dry_run": true
    }"#;
    let send_req: IpcRequest = serde_json::from_str(send_raw).expect("parse send request");
    assert_eq!(send_req.id, 99);
    assert_eq!(send_req.cmd, "send_message");
    assert_eq!(send_req.target_username.as_deref(), Some("huylong276"));
    assert_eq!(send_req.dry_run, Some(true));

    let card_raw = r#"{
        "id": 100,
        "cmd": "send_video_card",
        "cookies_path": "/tmp/cookies.json",
        "target_username": "huylong276",
        "candidate_uids": ["6790873866824434689"],
        "video_item_id": "7692788440974298375",
        "author_uid": "7680477208565941269",
        "author_sec_uid": "MS4wLjABAAAAOsSQzEY6",
        "author_name": "Duc Trung",
        "thumb_url": "https://example.com/thumb.jpg",
        "cover_url": "https://example.com/cover.jpg",
        "use_websocket": true,
        "dry_run": true
    }"#;
    let card_req: IpcRequest = serde_json::from_str(card_raw).expect("parse video card request");
    assert_eq!(card_req.id, 100);
    assert_eq!(card_req.cmd, "send_video_card");
    assert_eq!(card_req.use_websocket, Some(true));
    assert_eq!(
        card_req.video_item_id.as_deref(),
        Some("7692788440974298375")
    );
    assert_eq!(card_req.author_name.as_deref(), Some("Duc Trung"));
}

#[test]
fn test_ipc_response_serialization() {
    let success = IpcResponse::success(1, serde_json::json!({ "pong": true }));
    let json_success = serde_json::to_string(&success).unwrap();
    assert!(json_success.contains(r#""ok":true"#));
    assert!(json_success.contains(r#""pong":true"#));

    let err = IpcResponse::err(2, "Session expired".to_string());
    let json_err = serde_json::to_string(&err).unwrap();
    assert!(json_err.contains(r#""ok":false"#));
    assert!(json_err.contains(r#""error":"Session expired""#));

    let err_coded = IpcResponse::err_with_code(
        3,
        "UNSUPPORTED_MESSAGE_TYPE: plain text not supported".to_string(),
        "UNSUPPORTED_MESSAGE_TYPE".to_string(),
    );
    let json_coded = serde_json::to_string(&err_coded).unwrap();
    assert!(json_coded.contains(r#""ok":false"#));
    assert!(json_coded.contains(r#""error_code":"UNSUPPORTED_MESSAGE_TYPE""#));
}

#[test]
fn test_message_classification_video_card() {
    // 1. Explicit cmd: send_video_card
    let raw1 = r#"{"id": 1, "cmd": "send_video_card", "video_item_id": "7692788440974298375"}"#;
    let req1: IpcRequest = serde_json::from_str(raw1).unwrap();
    match req1.classify_message() {
        ClassifiedMessage::VideoCard { video_item_id, .. } => {
            assert_eq!(video_item_id, "7692788440974298375");
        }
        other => panic!("Expected VideoCard, got {other:?}"),
    }

    // 2. Explicit message_type: video_card
    let raw2 = r#"{"id": 2, "cmd": "send_message", "message_type": "video_card", "video_item_id": "7692788440974298375"}"#;
    let req2: IpcRequest = serde_json::from_str(raw2).unwrap();
    match req2.classify_message() {
        ClassifiedMessage::VideoCard { video_item_id, .. } => {
            assert_eq!(video_item_id, "7692788440974298375");
        }
        other => panic!("Expected VideoCard, got {other:?}"),
    }

    // 3. Inferred VideoCard from existing Python callers passing video_item_id without text
    let raw3 = r#"{"id": 3, "cmd": "send_message", "video_item_id": "7692788440974298375"}"#;
    let req3: IpcRequest = serde_json::from_str(raw3).unwrap();
    match req3.classify_message() {
        ClassifiedMessage::VideoCard { video_item_id, .. } => {
            assert_eq!(video_item_id, "7692788440974298375");
        }
        other => panic!("Expected VideoCard, got {other:?}"),
    }
}

#[test]
fn test_message_classification_plain_text() {
    // 1. Explicit message_type: text
    let raw1 =
        r#"{"id": 1, "cmd": "send_message", "message_type": "text", "text": "Hello TikTok"}"#;
    let req1: IpcRequest = serde_json::from_str(raw1).unwrap();
    match req1.classify_message() {
        ClassifiedMessage::PlainText(text) => assert_eq!(text, "Hello TikTok"),
        other => panic!("Expected PlainText, got {other:?}"),
    }

    // 2. Inferred plain text from text field without video_item_id
    let raw2 = r#"{"id": 2, "cmd": "send_message", "text": "Hello World"}"#;
    let req2: IpcRequest = serde_json::from_str(raw2).unwrap();
    match req2.classify_message() {
        ClassifiedMessage::PlainText(text) => assert_eq!(text, "Hello World"),
        other => panic!("Expected PlainText, got {other:?}"),
    }
}

#[test]
fn test_message_classification_unsupported() {
    let raw = r#"{"id": 1, "cmd": "send_message", "message_type": "audio", "audio_url": "https://example.com/a.mp3"}"#;
    let req: IpcRequest = serde_json::from_str(raw).unwrap();
    match req.classify_message() {
        ClassifiedMessage::Unsupported(typ) => assert_eq!(typ, "audio"),
        other => panic!("Expected Unsupported, got {other:?}"),
    }
}

#[test]
fn test_message_classification_ambiguous_and_missing() {
    // Both video_item_id and text present without explicit message_type
    let raw_ambig = r#"{"id": 1, "cmd": "send_message", "video_item_id": "7692788440974298375", "text": "conflicting text"}"#;
    let req_ambig: IpcRequest = serde_json::from_str(raw_ambig).unwrap();
    match req_ambig.classify_message() {
        ClassifiedMessage::Ambiguous(msg) => {
            assert!(msg.contains("Both 'video_item_id' and 'text' fields are present"));
        }
        other => panic!("Expected Ambiguous, got {other:?}"),
    }

    // Missing payload
    let raw_missing = r#"{"id": 2, "cmd": "send_message", "target_username": "bob"}"#;
    let req_missing: IpcRequest = serde_json::from_str(raw_missing).unwrap();
    match req_missing.classify_message() {
        ClassifiedMessage::Missing => {}
        other => panic!("Expected Missing, got {other:?}"),
    }
}

#[test]
fn test_device_id_resolution_order() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "sess123".to_string());
    cookies.insert("device_id".to_string(), "cookie_did_111".to_string());

    let mut session = Session::new(cookies, None);
    session.device_id = Some("context_did_222".to_string());

    // 1. Explicit argument overrides everything
    assert_eq!(
        session
            .resolve_device_id(Some("explicit_did_333"))
            .as_deref(),
        Some("explicit_did_333")
    );

    // 2. Session context overrides cookies
    assert_eq!(
        session.resolve_device_id(None).as_deref(),
        Some("context_did_222")
    );

    // 3. Fallback to cookies when context is None
    session.device_id = None;
    assert_eq!(
        session.resolve_device_id(None).as_deref(),
        Some("cookie_did_111")
    );

    // 4. Return None when no device_id exists anywhere (NEVER fabricate a fallback!)
    let mut clean_cookies = HashMap::new();
    clean_cookies.insert("sessionid".to_string(), "sess123".to_string());
    let clean_session = Session::new(clean_cookies, None);
    assert_eq!(clean_session.resolve_device_id(None), None);
}

#[tokio::test]
async fn test_ipc_handle_request_plain_text_rejected() {
    let req = IpcRequest {
        id: 10,
        cmd: "send_message".to_string(),
        cookies_path: None,
        cookies: Some(
            [("sessionid".to_string(), "sess".to_string())]
                .into_iter()
                .collect(),
        ),
        target_username: Some("bob".to_string()),
        candidate_uids: None,
        message_type: Some("text".to_string()),
        video_item_id: None,
        text: Some("Hello World".to_string()),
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
        dry_run: Some(true),
        use_websocket: None,
        ..Default::default()
    };

    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert_eq!(resp.error_code.as_deref(), Some("UNSUPPORTED_MESSAGE_TYPE"));
    assert!(resp
        .error
        .unwrap()
        .contains("Plain text message format is not supported"));
}

#[tokio::test]
async fn test_ipc_handle_request_ambiguous_rejected() {
    let req = IpcRequest {
        id: 11,
        cmd: "send_message".to_string(),
        cookies_path: None,
        cookies: Some(
            [("sessionid".to_string(), "sess".to_string())]
                .into_iter()
                .collect(),
        ),
        target_username: Some("bob".to_string()),
        candidate_uids: None,
        message_type: None,
        video_item_id: Some("7692788440974298375".to_string()),
        text: Some("both video and text".to_string()),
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
        dry_run: Some(true),
        use_websocket: None,
        ..Default::default()
    };

    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert_eq!(resp.error_code.as_deref(), Some("AMBIGUOUS_MESSAGE_TYPE"));
}

#[tokio::test]
async fn test_ipc_handle_request_missing_rejected() {
    let req = IpcRequest {
        id: 12,
        cmd: "send_message".to_string(),
        cookies_path: None,
        cookies: Some(
            [("sessionid".to_string(), "sess".to_string())]
                .into_iter()
                .collect(),
        ),
        target_username: Some("bob".to_string()),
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
        dry_run: Some(true),
        use_websocket: None,
        ..Default::default()
    };

    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert_eq!(resp.error_code.as_deref(), Some("MISSING_MESSAGE_TYPE"));
}

#[tokio::test]
async fn test_ipc_handle_request_ping_backward_compatibility() {
    let req = IpcRequest {
        id: 1,
        cmd: "ping".to_string(),
        cookies_path: None,
        cookies: None,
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
    assert!(resp.ok);
    assert_eq!(
        resp.result.unwrap().get("pong"),
        Some(&serde_json::Value::Bool(true))
    );
}

#[tokio::test]
async fn test_ipc_handle_request_get_messages_without_session() {
    let req = IpcRequest {
        id: 101,
        cmd: "get_messages".to_string(),
        conversation_id: Some("0:1:123:456".to_string()),
        ..Default::default()
    };
    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert!(resp.error.unwrap().contains("cookies"));
}

#[tokio::test]
async fn test_ipc_handle_request_scan_conversations_without_session() {
    let req = IpcRequest {
        id: 102,
        cmd: "scan_conversations".to_string(),
        ..Default::default()
    };
    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert!(resp.error.unwrap().contains("cookies"));
}

#[tokio::test]
async fn test_ipc_validate_context_missing_device_id() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "sess_val_123".to_string());
    let req = IpcRequest {
        id: 200,
        cmd: "validate_context".to_string(),
        cookies: Some(cookies),
        device_id: None,
        ..Default::default()
    };
    let resp = IpcServer::handle_request(req).await;
    assert!(!resp.ok);
    assert_eq!(resp.error_code.as_deref(), Some("MISSING_SESSION_CONTEXT"));
}

#[tokio::test]
async fn test_ipc_validate_context_explicit_device_id() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "sess_val_123".to_string());
    let req = IpcRequest {
        id: 201,
        cmd: "validate_context".to_string(),
        cookies: Some(cookies),
        device_id: Some("7656371827538658836".to_string()),
        ..Default::default()
    };
    let resp = IpcServer::handle_request(req).await;
    assert!(resp.ok);
    let res = resp.result.unwrap();
    assert_eq!(res.get("valid"), Some(&serde_json::Value::Bool(true)));
    assert_eq!(
        res.get("device_id"),
        Some(&serde_json::Value::String(
            "7656371827538658836".to_string()
        ))
    );
    assert_eq!(
        res.get("source"),
        Some(&serde_json::Value::String("explicit_argument".to_string()))
    );
}

#[tokio::test]
async fn test_ipc_validate_context_cookie_device_id() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "sess_val_123".to_string());
    cookies.insert("device_id".to_string(), "7656371827538658836".to_string());
    let req = IpcRequest {
        id: 202,
        cmd: "validate_context".to_string(),
        cookies: Some(cookies),
        device_id: None,
        ..Default::default()
    };
    let resp = IpcServer::handle_request(req).await;
    assert!(resp.ok);
    let res = resp.result.unwrap();
    assert_eq!(res.get("valid"), Some(&serde_json::Value::Bool(true)));
    assert_eq!(
        res.get("device_id"),
        Some(&serde_json::Value::String(
            "7656371827538658836".to_string()
        ))
    );
    assert_eq!(
        res.get("source"),
        Some(&serde_json::Value::String("cookie".to_string()))
    );
}
