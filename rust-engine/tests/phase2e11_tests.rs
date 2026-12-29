use daily_streak_engine::delivery::DeliveryEngine;
use daily_streak_engine::ipc::{ClassifiedMessage, IpcRequest};
use daily_streak_engine::message::{SendMessageRequest, VideoCardPayload};
use daily_streak_engine::session::Session;
use daily_streak_engine::transport::Transport;
use daily_streak_engine::types::DeliveryStatus;
use std::collections::HashMap;

#[test]
fn test_ipc_classify_valid_numeric_video_id() {
    let req = IpcRequest {
        cmd: "send_message".to_string(),
        message_type: Some("video_card".to_string()),
        video_item_id: Some("7692788440974298375".to_string()),
        author_name: Some("Duc Trung".to_string()),
        ..Default::default()
    };

    match req.classify_message() {
        ClassifiedMessage::VideoCard {
            video_item_id,
            author_name,
            ..
        } => {
            assert_eq!(video_item_id, "7692788440974298375");
            assert_eq!(author_name, "Duc Trung");
        }
        other => panic!("Expected ClassifiedMessage::VideoCard, got {:?}", other),
    }
}

#[test]
fn test_ipc_classify_rejects_photo_url_as_video_item_id() {
    let req = IpcRequest {
        cmd: "send_message".to_string(),
        message_type: Some("video_card".to_string()),
        video_item_id: Some(
            "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612".to_string(),
        ),
        ..Default::default()
    };

    match req.classify_message() {
        ClassifiedMessage::Unsupported(reason) => {
            assert!(reason.contains("PHOTO_UNSUPPORTED"));
            assert!(reason.contains("photo carousel post"));
        }
        other => panic!("Expected ClassifiedMessage::Unsupported, got {:?}", other),
    }
}

#[test]
fn test_ipc_classify_rejects_non_numeric_token() {
    let req = IpcRequest {
        cmd: "send_message".to_string(),
        message_type: Some("video_card".to_string()),
        video_item_id: Some("ZSbY1soeC".to_string()),
        ..Default::default()
    };

    match req.classify_message() {
        ClassifiedMessage::Unsupported(reason) => {
            assert!(reason.contains("UNKNOWN_CONTENT_TYPE"));
            assert!(reason.contains("non-numeric"));
        }
        other => panic!("Expected ClassifiedMessage::Unsupported, got {:?}", other),
    }
}

#[test]
fn test_ipc_classify_explicit_photo_types() {
    let types = ["photo", "photo_carousel", "photo_unsupported"];
    for t in types {
        let req = IpcRequest {
            cmd: "send_message".to_string(),
            message_type: Some(t.to_string()),
            video_item_id: Some("7689322532134030612".to_string()),
            ..Default::default()
        };

        match req.classify_message() {
            ClassifiedMessage::Unsupported(reason) => {
                assert!(reason.contains("PHOTO_UNSUPPORTED"));
            }
            other => panic!(
                "Expected ClassifiedMessage::Unsupported for {}, got {:?}",
                t, other
            ),
        }
    }
}

#[test]
fn test_ipc_classify_explicit_unknown_content_type() {
    let req = IpcRequest {
        cmd: "send_message".to_string(),
        message_type: Some("unknown_content_type".to_string()),
        ..Default::default()
    };

    match req.classify_message() {
        ClassifiedMessage::Unsupported(reason) => {
            assert!(reason.contains("UNKNOWN_CONTENT_TYPE"));
        }
        other => panic!("Expected ClassifiedMessage::Unsupported, got {:?}", other),
    }
}

#[tokio::test]
async fn test_delivery_engine_presend_rejection_photo_item_id() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "dummy_session".to_string());
    cookies.insert("ttwid".to_string(), "1%7Cdummy".to_string());
    cookies.insert("device_id".to_string(), "7656371827538658836".to_string());

    let session = Session::new(cookies, None);
    let transport = Transport::new(session).expect("Transport::new failed");
    let engine = DeliveryEngine::new(&transport);

    let result = engine
        .execute_send_ws(
            "target_user",
            &[],
            "https://www.tiktok.com/@unicorns.edu/photo/7689322532134030612",
            "",
            "",
            "",
            "",
            "",
            None,
            None,
            None,
            Some("7656371827538658836"),
            false,
        )
        .await;

    // Must be confirmed not sent, zero live attempts
    assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
    assert!(result.detail.contains("PHOTO_UNSUPPORTED"));
    assert!(result.server_message_id.is_none());
}

#[tokio::test]
async fn test_delivery_engine_presend_rejection_non_numeric_item_id() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "dummy_session".to_string());
    cookies.insert("ttwid".to_string(), "1%7Cdummy".to_string());
    cookies.insert("device_id".to_string(), "7656371827538658836".to_string());

    let session = Session::new(cookies, None);
    let transport = Transport::new(session).expect("Transport::new failed");
    let engine = DeliveryEngine::new(&transport);

    let result = engine
        .execute_send_ws(
            "target_user",
            &[],
            "ZSbY1soeC",
            "",
            "",
            "",
            "",
            "",
            None,
            None,
            None,
            Some("7656371827538658836"),
            false,
        )
        .await;

    assert_eq!(result.status, DeliveryStatus::ConfirmedNotSent);
    assert!(result.detail.contains("UNKNOWN_CONTENT_TYPE"));
    assert!(result.server_message_id.is_none());
}

#[test]
fn test_video_card_payload_regression_standard_video() {
    let payload = VideoCardPayload::new(
        "7692788440974298375",
        "7560756121511429140",
        "MS4wLjABAAAA",
        "Duc Trung",
        "https://example.com/thumb.jpg",
        "https://example.com/cover.jpg",
        Some(576),
        Some(1024),
    );

    assert_eq!(payload.awe_type, 800);
    assert_eq!(payload.item_id, "7692788440974298375");

    let json_str = payload.to_json().expect("to_json failed");
    assert!(json_str.contains("\"aweType\":800"));
    assert!(json_str.contains("\"itemId\":\"7692788440974298375\""));

    let req = SendMessageRequest::new_video_card(
        "0:1:7189841974567945243:7560756121511429140",
        12345,
        "uuid-test-1234",
        json_str,
    );

    assert_eq!(req.message_type, 8);
    assert_eq!(req.conversation_type, 1);
    assert_eq!(req.client_message_id, "uuid-test-1234");

    let encoded_bytes = req.encode_to_envelope_payload();
    assert!(!encoded_bytes.is_empty());

    let decoded = SendMessageRequest::decode_from_envelope_payload(&encoded_bytes)
        .expect("decode_from_envelope_payload failed");
    assert_eq!(decoded.message_type, 8);
    assert_eq!(
        decoded.conversation_id,
        "0:1:7189841974567945243:7560756121511429140"
    );
    assert_eq!(decoded.client_message_id, "uuid-test-1234");
}
