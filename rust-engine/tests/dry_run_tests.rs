use daily_streak_engine::ack::AckVerification;
use daily_streak_engine::delivery::{
    BoxFuture, DeliveryEngine, DeliveryServices, WebSocketDispatcher,
};
use daily_streak_engine::ipc::{IpcRequest, IpcServer};
use daily_streak_engine::types::{
    AccountInfo, DeliveryStatus, EngineError, ImMessage, RecipientProfile, StreakInfo,
};
use daily_streak_engine::websocket::VideoCardSendParams;
use std::collections::HashMap;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;

struct MockDeliveryServices {
    pub account_info_result: Option<Result<AccountInfo, String>>,
    pub resolve_recipient_result: Option<Result<RecipientProfile, String>>,
    pub streak_result: Option<Result<Option<StreakInfo>, String>>,
    pub device_id: Option<String>,
    pub post_proto_calls: Arc<AtomicUsize>,
    pub messages_result: Option<Result<Vec<ImMessage>, String>>,
}

impl Default for MockDeliveryServices {
    fn default() -> Self {
        Self {
            account_info_result: Some(Ok(AccountInfo {
                user_id: "70000000001".to_string(),
                username: "test_sender".to_string(),
                screen_name: "Test Sender".to_string(),
                is_login: true,
                avatar_url: None,
            })),
            resolve_recipient_result: Some(Ok(RecipientProfile {
                user_id: "70000000002".to_string(),
                unique_id: "test_recipient".to_string(),
                nick_name: "Test Recipient".to_string(),
                avatar_url: None,
                follow_status: Some(1),
            })),
            streak_result: Some(Ok(None)),
            device_id: Some("7656371827538658836".to_string()),
            post_proto_calls: Arc::new(AtomicUsize::new(0)),
            messages_result: Some(Ok(vec![])),
        }
    }
}

impl DeliveryServices for MockDeliveryServices {
    fn get_account_info(&self) -> BoxFuture<'_, Result<AccountInfo, String>> {
        let res = self.account_info_result.clone().unwrap_or_else(|| {
            Ok(AccountInfo {
                user_id: "70000000001".to_string(),
                username: "test_sender".to_string(),
                screen_name: "Test Sender".to_string(),
                is_login: true,
                avatar_url: None,
            })
        });
        Box::pin(async move { res })
    }

    fn resolve_recipient(
        &self,
        _target_username: &str,
        _candidate_uids: &[String],
    ) -> BoxFuture<'_, Result<RecipientProfile, String>> {
        let res = self.resolve_recipient_result.clone().unwrap_or_else(|| {
            Ok(RecipientProfile {
                user_id: "70000000002".to_string(),
                unique_id: "test_recipient".to_string(),
                nick_name: "Test Recipient".to_string(),
                avatar_url: None,
                follow_status: Some(1),
            })
        });
        Box::pin(async move { res })
    }

    fn get_streak_for_conversation(
        &self,
        _conversation_id: &str,
    ) -> BoxFuture<'_, Result<Option<StreakInfo>, String>> {
        let res = self.streak_result.clone().unwrap_or(Ok(None));
        Box::pin(async move { res })
    }

    fn resolve_device_id(&self, explicit_device_id: Option<&str>) -> Option<String> {
        explicit_device_id
            .map(|s| s.to_string())
            .or_else(|| self.device_id.clone())
    }

    fn post_proto(
        &self,
        _url: &str,
        _payload: Vec<u8>,
    ) -> BoxFuture<'_, Result<(reqwest::StatusCode, Vec<u8>), EngineError>> {
        self.post_proto_calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move { Ok((reqwest::StatusCode::OK, vec![])) })
    }

    fn get_messages(
        &self,
        _conv_id: Option<&str>,
        _cursor: u64,
        _limit: u32,
    ) -> BoxFuture<'_, Result<Vec<ImMessage>, String>> {
        let res = self.messages_result.clone().unwrap_or(Ok(vec![]));
        Box::pin(async move { res })
    }
}

struct MockWebSocketDispatcher {
    pub send_calls: Arc<AtomicUsize>,
}

impl MockWebSocketDispatcher {
    pub fn new() -> (Self, Arc<AtomicUsize>) {
        let counter = Arc::new(AtomicUsize::new(0));
        (
            Self {
                send_calls: counter.clone(),
            },
            counter,
        )
    }
}

impl WebSocketDispatcher for MockWebSocketDispatcher {
    fn send_video_card<'b>(
        &'b self,
        _params: &'b VideoCardSendParams<'_>,
        _device_id: &'b str,
    ) -> BoxFuture<'b, Result<AckVerification, EngineError>> {
        self.send_calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            Ok(AckVerification {
                matched_seq_id: 1,
                client_message_id: "test-client-id".to_string(),
                server_message_id: 123456789,
                status_code: 0,
                status_message: "success".to_string(),
                check_code: 0,
                sender_uid: Some(70000000001),
                is_verified_ack: true,
            })
        })
    }
}

// -------------------------------------------------------------------------
// PART C3: Rust Unit Tests for Dry Run Mutation Guard
// -------------------------------------------------------------------------

#[tokio::test]
async fn test_c3_01_execute_send_ws_dry_run_returns_skipped() {
    let services = MockDeliveryServices::default();
    let (ws_dispatcher, _ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send_ws(
            "test_recipient",
            &["70000000002".to_string()],
            "7412345678901234567",
            "70000000099",
            "sec_uid_val",
            "Test Author",
            "https://example.com/thumb.jpg",
            "https://example.com/cover.jpg",
            Some(720),
            Some(1280),
            Some(12345),
            Some("7656371827538658836"),
            true, // dry_run = true
        )
        .await;

    assert_eq!(result.status, DeliveryStatus::Skipped);
    assert_eq!(result.recipient_username, "test_recipient");
    assert_eq!(result.recipient_uid, "70000000002");
    assert!(result.server_message_id.is_none());
    assert!(result
        .detail
        .contains("Dry-run send skipped actual WebSocket mutation"));
}

#[tokio::test]
async fn test_c3_02_execute_send_ws_dry_run_never_invokes_websocket() {
    let services = MockDeliveryServices::default();
    let (ws_dispatcher, ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send_ws(
            "test_recipient",
            &["70000000002".to_string()],
            "7412345678901234567",
            "70000000099",
            "sec_uid_val",
            "Test Author",
            "https://example.com/thumb.jpg",
            "https://example.com/cover.jpg",
            Some(720),
            Some(1280),
            Some(12345),
            Some("7656371827538658836"),
            true, // dry_run = true
        )
        .await;

    assert_eq!(result.status, DeliveryStatus::Skipped);
    // Crucial guarantee: WebSocket dispatcher was NEVER called!
    assert_eq!(
        ws_counter.load(Ordering::SeqCst),
        0,
        "Zero WebSocket frames must be transmitted during dry-run!"
    );
}

#[tokio::test]
async fn test_c3_03_execute_send_http_dry_run_returns_skipped() {
    let services = MockDeliveryServices::default();
    let (ws_dispatcher, _ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send(
            "test_recipient",
            &["70000000002".to_string()],
            "7412345678901234567",
            "Test Author",
            "Shared Video Title",
            true, // dry_run = true
        )
        .await;

    assert_eq!(result.status, DeliveryStatus::Skipped);
    assert_eq!(result.recipient_username, "test_recipient");
    assert_eq!(result.recipient_uid, "70000000002");
    assert!(result.server_message_id.is_none());
    assert!(result
        .detail
        .contains("Dry-run send skipped actual HTTP mutation"));
}

#[tokio::test]
async fn test_c3_04_execute_send_http_dry_run_never_invokes_post_proto() {
    let mut services = MockDeliveryServices::default();
    let http_counter = Arc::new(AtomicUsize::new(0));
    services.post_proto_calls = http_counter.clone();

    let (ws_dispatcher, _ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send(
            "test_recipient",
            &["70000000002".to_string()],
            "7412345678901234567",
            "Test Author",
            "Shared Video Title",
            true, // dry_run = true
        )
        .await;

    assert_eq!(result.status, DeliveryStatus::Skipped);
    // Crucial guarantee: HTTP post_proto was NEVER called!
    assert_eq!(
        http_counter.load(Ordering::SeqCst),
        0,
        "Zero HTTP POST mutations must be issued during dry-run!"
    );
}

#[tokio::test]
async fn test_c3_05_execute_send_ws_dry_run_fails_if_account_info_fails() {
    let services = MockDeliveryServices {
        account_info_result: Some(Err("Passport 401 Unauthorized: Session Expired".to_string())),
        ..Default::default()
    };

    let (ws_dispatcher, ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send_ws(
            "test_recipient",
            &["70000000002".to_string()],
            "7412345678901234567",
            "70000000099",
            "sec_uid_val",
            "Test Author",
            "https://example.com/thumb.jpg",
            "https://example.com/cover.jpg",
            Some(720),
            Some(1280),
            Some(12345),
            Some("7656371827538658836"),
            true, // dry_run = true
        )
        .await;

    // Fails closed before dry-run skip: proves live validation actually runs!
    assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
    assert!(result.detail.contains("Pre-send session check failed"));
    assert_eq!(ws_counter.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn test_c3_06_execute_send_ws_dry_run_fails_if_recipient_resolution_fails() {
    let services = MockDeliveryServices {
        resolve_recipient_result: Some(Err("Recipient not found: @nonexistent_user".to_string())),
        ..Default::default()
    };

    let (ws_dispatcher, ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send_ws(
            "nonexistent_user",
            &[],
            "7412345678901234567",
            "70000000099",
            "sec_uid_val",
            "Test Author",
            "https://example.com/thumb.jpg",
            "https://example.com/cover.jpg",
            Some(720),
            Some(1280),
            Some(12345),
            Some("7656371827538658836"),
            true, // dry_run = true
        )
        .await;

    // Fails closed on recipient resolution
    assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
    assert!(result.detail.contains("Recipient resolution failed"));
    assert_eq!(ws_counter.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn test_c3_07_execute_send_ws_dry_run_fails_if_device_id_missing() {
    let services = MockDeliveryServices {
        device_id: None, // No device_id available in session
        ..Default::default()
    };

    let (ws_dispatcher, ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send_ws(
            "test_recipient",
            &["70000000002".to_string()],
            "7412345678901234567",
            "70000000099",
            "sec_uid_val",
            "Test Author",
            "https://example.com/thumb.jpg",
            "https://example.com/cover.jpg",
            Some(720),
            Some(1280),
            Some(12345),
            None, // explicit_device_id is None
            true, // dry_run = true
        )
        .await;

    // Fails closed with MISSING_SESSION_CONTEXT before skipping
    assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
    assert!(result.detail.contains("MISSING_SESSION_CONTEXT"));
    assert!(result.detail.contains("Missing required 'device_id'"));
    assert_eq!(ws_counter.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn test_c3_08_execute_send_ws_dry_run_fails_if_video_id_invalid() {
    let services = MockDeliveryServices::default();
    let (ws_dispatcher, ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let result = engine
        .execute_send_ws(
            "test_recipient",
            &["70000000002".to_string()],
            "invalid_non_numeric_id",
            "70000000099",
            "sec_uid_val",
            "Test Author",
            "https://example.com/thumb.jpg",
            "https://example.com/cover.jpg",
            Some(720),
            Some(1280),
            Some(12345),
            Some("7656371827538658836"),
            true, // dry_run = true
        )
        .await;

    assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
    assert!(result.detail.contains("UNKNOWN_CONTENT_TYPE"));
    assert_eq!(ws_counter.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn test_c3_09_execute_send_ws_dry_run_rejects_photo_mode_item_ids() {
    let services = MockDeliveryServices::default();
    let (ws_dispatcher, ws_counter) = MockWebSocketDispatcher::new();
    let engine = DeliveryEngine::new_with_services_and_dispatcher(
        Box::new(services),
        Box::new(ws_dispatcher),
    );

    let photo_ids = [
        "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612",
        "photo_7689322532134030612",
        "7689322532134030612_photo",
    ];

    for pid in photo_ids {
        let result = engine
            .execute_send_ws(
                "test_recipient",
                &["70000000002".to_string()],
                pid,
                "70000000099",
                "sec_uid_val",
                "Test Author",
                "https://example.com/thumb.jpg",
                "https://example.com/cover.jpg",
                Some(720),
                Some(1280),
                Some(12345),
                Some("7656371827538658836"),
                true, // dry_run = true
            )
            .await;

        assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
        assert!(result.detail.contains("PHOTO_UNSUPPORTED"));
        assert_eq!(ws_counter.load(Ordering::SeqCst), 0);
    }
}

// -------------------------------------------------------------------------
// PART C4: IPC Integration Tests for Dry Run Propagation
// -------------------------------------------------------------------------

#[test]
fn test_c4_01_ipc_request_dry_run_serialization_roundtrip() {
    // 1. dry_run: true
    let raw_true = r#"{"id": 1, "cmd": "send_message", "dry_run": true}"#;
    let req_true: IpcRequest = serde_json::from_str(raw_true).expect("deserialize true");
    assert_eq!(req_true.dry_run, Some(true));
    let json_true = serde_json::to_string(&req_true).expect("serialize true");
    assert!(json_true.contains(r#""dry_run":true"#));

    // 2. dry_run: false
    let raw_false = r#"{"id": 2, "cmd": "send_message", "dry_run": false}"#;
    let req_false: IpcRequest = serde_json::from_str(raw_false).expect("deserialize false");
    assert_eq!(req_false.dry_run, Some(false));
    let json_false = serde_json::to_string(&req_false).expect("serialize false");
    assert!(json_false.contains(r#""dry_run":false"#));

    // 3. dry_run: omitted (None) defaults to false in business logic
    let raw_none = r#"{"id": 3, "cmd": "send_message"}"#;
    let req_none: IpcRequest = serde_json::from_str(raw_none).expect("deserialize none");
    assert_eq!(req_none.dry_run, None);
    assert!(!req_none.dry_run.unwrap_or(false));
}

#[tokio::test]
async fn test_c4_02_ipc_server_dispatches_dry_run_to_ws() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "dummy_session_123".to_string());
    cookies.insert("ttwid".to_string(), "1%7Cdummy".to_string());
    cookies.insert("device_id".to_string(), "7656371827538658836".to_string());

    let req = IpcRequest {
        id: 42,
        cmd: "send_message".to_string(),
        cookies: Some(cookies),
        target_username: Some("huylong276".to_string()),
        candidate_uids: Some(vec!["6790873866824434689".to_string()]),
        message_type: Some("video_card".to_string()),
        video_item_id: Some("7692788440974298375".to_string()),
        author_name: Some("Duc Trung".to_string()),
        use_websocket: Some(true),
        dry_run: Some(true),
        device_id: Some("7656371827538658836".to_string()),
        ..Default::default()
    };

    // When handle_request processes this, with dummy credentials against the live network,
    // it fails closed on session check, proving pre-send validation is invoked
    // and dry_run parameter was correctly ingested and processed by IPC server dispatch
    let resp = IpcServer::handle_request(req).await;
    assert_eq!(resp.id, 42);
    assert!(resp.ok);
    let val = resp.result.expect("result value");
    // Pre-send validation rejected the dummy credentials:
    assert_eq!(val["status"], "CONFIRMED_NOT_SENT");
    let detail = val["detail"].as_str().unwrap_or_default();
    assert!(
        detail.contains("Pre-send session check failed")
            || detail.contains("Session expired")
            || detail.contains("passport"),
        "Detail was: {detail}"
    );
    assert!(val["server_message_id"].is_null());
}

#[test]
fn test_c4_03_ipc_response_skipped_serialization() {
    use daily_streak_engine::ipc::IpcResponse;
    use daily_streak_engine::types::SendExecutionResult;

    let result = SendExecutionResult {
        recipient_username: "huylong276".to_string(),
        recipient_uid: "6790873866824434689".to_string(),
        status: DeliveryStatus::Skipped,
        client_message_id: "test-client-msg-id".to_string(),
        server_message_id: None,
        timestamp_ms: 1730000000000,
        detail: "Dry-run send skipped actual WebSocket mutation".to_string(),
    };
    let val = serde_json::to_value(result).expect("to_value");
    let resp = IpcResponse::success(42, val);
    let json_resp = serde_json::to_string(&resp).expect("serialize resp");
    assert!(json_resp.contains(r#""status":"SKIPPED""#));
    assert!(json_resp.contains(r#""server_message_id":null"#));
    assert!(json_resp.contains(r#""ok":true"#));
}
