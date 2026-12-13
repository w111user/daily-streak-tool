use daily_streak_engine::conversation::ConversationClient;
use daily_streak_engine::types::{DeliveryStatus, ImMessage};

#[test]
fn test_conversation_id_ordering() {
    let conv1 = ConversationClient::build_conversation_id("100", "200");
    let conv2 = ConversationClient::build_conversation_id("200", "100");
    assert_eq!(conv1, "0:1:100:200");
    assert_eq!(conv2, "0:1:100:200");
}

#[test]
fn test_find_verified_message_success() {
    let target_uuid = "e8913926-805c-43f9-bdc7-2c97693ef909";
    let sender_uid = 70000000001;

    let msgs = vec![
        ImMessage {
            conversation_id: "0:1:70000000001:70000000002".to_string(),
            server_message_id: 111111,
            create_time_us: 1730000000000 * 1000,
            create_time_ms: 1730000000000,
            message_type: 8,
            sender_uid,
            content: "old message".to_string(),
            client_message_id: Some("other-uuid".to_string()),
        },
        ImMessage {
            conversation_id: "0:1:70000000001:70000000002".to_string(),
            server_message_id: 222222,
            create_time_us: 1730005000000 * 1000,
            create_time_ms: 1730005000000,
            message_type: 8,
            sender_uid,
            content: "target message".to_string(),
            client_message_id: Some(target_uuid.to_string()),
        },
    ];

    let found =
        ConversationClient::find_verified_message(&msgs, target_uuid, sender_uid, 1730004000000);
    assert!(found.is_some());
    assert_eq!(found.unwrap().server_message_id, 222222);
}

#[test]
fn test_find_verified_message_rejects_wrong_sender_or_time() {
    let target_uuid = "e8913926-805c-43f9-bdc7-2c97693ef909";
    let sender_uid = 70000000001;

    let msgs = vec![ImMessage {
        conversation_id: "0:1:70000000001:70000000002".to_string(),
        server_message_id: 222222,
        create_time_us: 1730005000000 * 1000,
        create_time_ms: 1730005000000,
        message_type: 8,
        sender_uid: 99999999999, // wrong sender
        content: "target message".to_string(),
        client_message_id: Some(target_uuid.to_string()),
    }];

    // Fails on sender mismatch
    let found =
        ConversationClient::find_verified_message(&msgs, target_uuid, sender_uid, 1730004000000);
    assert!(found.is_none());

    // Fails on time too old
    let found_time =
        ConversationClient::find_verified_message(&msgs, target_uuid, 99999999999, 1730010000000);
    assert!(found_time.is_none());
}

#[test]
fn test_delivery_status_invariants() {
    // Verified cannot equal Unconfirmed
    assert_ne!(DeliveryStatus::Verified, DeliveryStatus::Unconfirmed);
    // Unconfirmed is distinct from ConfirmedNotSent
    assert_ne!(
        DeliveryStatus::Unconfirmed,
        DeliveryStatus::ConfirmedNotSent
    );
    // AcknowledgedUnconfirmed is distinct from Verified
    assert_ne!(
        DeliveryStatus::AcknowledgedUnconfirmed,
        DeliveryStatus::Verified
    );
    // AcknowledgedUnconfirmed is distinct from Unconfirmed
    assert_ne!(
        DeliveryStatus::AcknowledgedUnconfirmed,
        DeliveryStatus::Unconfirmed
    );
    // AcknowledgedUnconfirmed is distinct from ConfirmedNotSent
    assert_ne!(
        DeliveryStatus::AcknowledgedUnconfirmed,
        DeliveryStatus::ConfirmedNotSent
    );

    assert_eq!(DeliveryStatus::Verified.to_string(), "VERIFIED");
    assert_eq!(DeliveryStatus::Unconfirmed.to_string(), "UNCONFIRMED");
    assert_eq!(
        DeliveryStatus::AcknowledgedUnconfirmed.to_string(),
        "ACKNOWLEDGED_UNCONFIRMED"
    );
    assert_eq!(
        DeliveryStatus::ConfirmedNotSent.to_string(),
        "CONFIRMED_NOT_SENT"
    );
    assert_eq!(DeliveryStatus::Skipped.to_string(), "SKIPPED");

    // Serde JSON roundtrip
    let json = serde_json::to_string(&DeliveryStatus::AcknowledgedUnconfirmed).unwrap();
    assert_eq!(json, "\"ACKNOWLEDGED_UNCONFIRMED\"");
    let decoded: DeliveryStatus = serde_json::from_str(&json).unwrap();
    assert_eq!(decoded, DeliveryStatus::AcknowledgedUnconfirmed);
}

#[test]
fn test_engine_error_timeout_distinction() {
    use daily_streak_engine::types::EngineError;

    // Non-timeout errors must return false for is_timeout()
    let err_internal = EngineError::Internal("test".to_string());
    assert!(!err_internal.is_timeout());

    let err_conf = EngineError::ConfirmedNotSent("pre-send failure".to_string());
    assert!(!err_conf.is_timeout());

    let err_unconf = EngineError::UnconfirmedDelivery("unconfirmed".to_string());
    assert!(!err_unconf.is_timeout());
}

#[test]
fn test_transport_error_classification_all_categories() {
    use daily_streak_engine::types::{DeliveryStatus, EngineError, TransportFailureCategory};

    // Category 1: DNS/connect failure before connection
    let cat1 = TransportFailureCategory::DnsOrConnectFailure;
    assert!(cat1.is_definitely_not_transmitted());
    assert_eq!(cat1.to_delivery_status(), DeliveryStatus::ConfirmedNotSent);

    // Category 2: Connection refused
    let cat2 = TransportFailureCategory::ConnectionRefused;
    assert!(cat2.is_definitely_not_transmitted());
    assert_eq!(cat2.to_delivery_status(), DeliveryStatus::ConfirmedNotSent);

    // Category 3: TLS handshake failure before request transmission
    let cat3 = TransportFailureCategory::TlsHandshakeFailure;
    assert!(cat3.is_definitely_not_transmitted());
    assert_eq!(cat3.to_delivery_status(), DeliveryStatus::ConfirmedNotSent);

    // Category 4: Request-body write failure (Ambiguous: headers/bytes may have reached wire)
    let cat4 = TransportFailureCategory::RequestBodyWriteFailure;
    assert!(!cat4.is_definitely_not_transmitted());
    assert_eq!(cat4.to_delivery_status(), DeliveryStatus::Unconfirmed);

    // Category 5: Connection reset after request transmission may have started
    let cat5 = TransportFailureCategory::ConnectionReset;
    assert!(!cat5.is_definitely_not_transmitted());
    assert_eq!(cat5.to_delivery_status(), DeliveryStatus::Unconfirmed);

    // Category 6: Timeout while waiting for response headers
    let cat6 = TransportFailureCategory::ResponseTimeout;
    assert!(!cat6.is_definitely_not_transmitted());
    assert_eq!(cat6.to_delivery_status(), DeliveryStatus::Unconfirmed);

    // Category 7: Response body read failure after HTTP response begins
    let cat7 = TransportFailureCategory::ResponseBodyReadFailure;
    assert!(!cat7.is_definitely_not_transmitted());
    assert_eq!(cat7.to_delivery_status(), DeliveryStatus::Unconfirmed);

    // Fallback: Ambiguous network error
    let cat8 = TransportFailureCategory::AmbiguousNetworkError;
    assert!(!cat8.is_definitely_not_transmitted());
    assert_eq!(cat8.to_delivery_status(), DeliveryStatus::Unconfirmed);

    // Verify EngineError propagation of category
    let err = EngineError::TransportFailure {
        category: TransportFailureCategory::ConnectionReset,
        error: "connection reset by peer".to_string(),
    };
    assert_eq!(
        err.transport_category(),
        Some(TransportFailureCategory::ConnectionReset)
    );
    assert_eq!(
        err.transport_category().unwrap().to_delivery_status(),
        DeliveryStatus::Unconfirmed
    );
}
