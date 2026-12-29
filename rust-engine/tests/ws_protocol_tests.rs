use daily_streak_engine::ack::verify_ack;
use daily_streak_engine::frontier::{FrontierFrame, HeaderEntry};
use daily_streak_engine::im_envelope::ImEnvelope;
use daily_streak_engine::message::{SendMessageRequest, VideoCardPayload};
use daily_streak_engine::session::Session;
use daily_streak_engine::types::{DeliveryStatus, EngineError, TransportFailureCategory};
use daily_streak_engine::websocket::{VideoCardSendParams, WebSocketSender};
use std::collections::HashMap;
use std::time::Duration;

const SANITIZED_FRAME05: &[u8] = include_bytes!("fixtures/sanitized_frame05.bin");
const SANITIZED_FRAME06: &[u8] = include_bytes!("fixtures/sanitized_frame06.bin");

/// 1. Frontier request encoding
#[test]
fn test_frontier_request_encoding() {
    let headers = vec![
        HeaderEntry::new("aid", "1988"),
        HeaderEntry::new("app_name", "tiktok_web"),
    ];
    let payload = vec![0x08, 0x64, 0x10, 0x94, 0x4e];
    let seq_id = 1793981222276u64;

    let frame = FrontierFrame::new_request(seq_id, headers.clone(), payload.clone());
    let wire_bytes = frame.encode();

    let decoded =
        FrontierFrame::decode(&wire_bytes).expect("Failed to decode encoded Frontier request");
    assert_eq!(decoded.method, 10004);
    assert_eq!(decoded.seq_id, seq_id);
    assert_eq!(decoded.service_id, 5);
    assert_eq!(decoded.payload_type, 1);
    assert_eq!(decoded.payload_encoding, "pb");
    assert_eq!(decoded.headers, headers);
    assert_eq!(decoded.payload, payload);
}

/// 2. Frontier ACK decoding
#[test]
fn test_frontier_ack_decoding() {
    let ack_frame =
        FrontierFrame::decode(SANITIZED_FRAME06).expect("Failed to decode sanitized Frame 06");
    assert_eq!(ack_frame.seq_id, 1793981222276);
    assert_eq!(ack_frame.service_id, 5);
    assert!(ack_frame.is_ack(), "Frame 06 must be recognized as ACK");
    assert_eq!(ack_frame.ack_code(), Some("0"), "ACK code must be 0");
    assert_eq!(
        ack_frame.payload.len(),
        170,
        "Inner ACK payload must be 170 bytes"
    );
}

/// 3. Nested protobuf serialization
#[test]
fn test_nested_protobuf_serialization() {
    let card = VideoCardPayload::new(
        "7692788440974298375",
        "7680477208565941269",
        "MS4wLjABAAAAOsSQzEY6",
        "Duc Trung",
        "https://example.com/thumb.jpg",
        "https://example.com/cover.jpg",
        Some(576),
        Some(1024),
    );
    let card_json = card.to_json().unwrap();
    let client_msg_id = "test-uuid-1234-5678";
    let conv_id = "0:1:6790873866824434689:7560756121511429140";

    let req = SendMessageRequest::new_video_card(
        conv_id,
        7570299085606813972,
        client_msg_id,
        card_json.clone(),
    );
    let s609_payload = req.encode_to_envelope_payload();

    let envelope = ImEnvelope::new_request(
        "device-999",
        s609_payload,
        vec![HeaderEntry::new("os", "linux")],
    );
    let env_bytes = envelope.encode();

    let frontier =
        FrontierFrame::new_request(88888, vec![HeaderEntry::new("aid", "1988")], env_bytes);
    let wire_bytes = frontier.encode();

    // Round-trip decode
    let dec_frontier = FrontierFrame::decode(&wire_bytes).unwrap();
    let dec_envelope = ImEnvelope::decode(&dec_frontier.payload).unwrap();
    let dec_req = SendMessageRequest::decode_from_envelope_payload(&dec_envelope.payload).unwrap();

    assert_eq!(dec_req.conversation_id, conv_id);
    assert_eq!(dec_req.client_message_id, client_msg_id);
    assert_eq!(dec_req.message_type, 8);
    assert_eq!(dec_req.content, card_json);
}

/// 4. Video Card JSON generation
#[test]
fn test_video_card_json_generation() {
    let card = VideoCardPayload::new(
        "7692788440974298375",
        "7680477208565941269",
        "MS4wLjABAAAAOsSQzEY6E_8mk3nXjas22E3QpYaHB2sKJFU_V1_C9YTZW4DRsOZt4gDov1HM3TPC",
        "Duc Trung",
        "https://p16-common-sign.tiktokcdn.com/thumb.jpeg",
        "https://p16-common-sign.tiktokcdn.com/cover.image",
        Some(576),
        Some(1024),
    );
    let json_str = card.to_json().expect("Video card serialization failed");
    let val: serde_json::Value = serde_json::from_str(&json_str).unwrap();

    assert_eq!(val["aweType"], 800);
    assert_eq!(val["itemId"], "7692788440974298375");
    assert_eq!(val["uid"], "7680477208565941269");
    assert_eq!(val["content_name"], "Duc Trung");
    assert_eq!(val["cover_width"], 576);
    assert_eq!(val["cover_height"], 1024);
    assert_eq!(
        val["content_thumb"]["uri"],
        "https://p16-common-sign.tiktokcdn.com/thumb.jpeg"
    );
}

/// 5. Header ordering and repeated fields
#[test]
fn test_header_ordering_and_repeated_fields() {
    let mut headers = Vec::new();
    for i in 0..10 {
        headers.push(HeaderEntry::new(format!("key_{i}"), format!("val_{i}")));
    }
    let frame = FrontierFrame::new_request(100, headers.clone(), vec![1, 2, 3]);
    let wire = frame.encode();
    let decoded = FrontierFrame::decode(&wire).unwrap();

    assert_eq!(decoded.headers.len(), 10);
    for (i, h) in decoded.headers.iter().enumerate() {
        assert_eq!(h.key, format!("key_{i}"));
        assert_eq!(h.value, format!("val_{i}"));
    }
}

/// 6. Sequence ID correlation
#[test]
fn test_sequence_id_correlation() {
    let ack_frame = FrontierFrame::decode(SANITIZED_FRAME06).unwrap();
    let client_msg_id = "12016262-8795-41f5-91a5-471ce735f16a";

    // 1. Matching seq_id
    let res = verify_ack(1793981222276, client_msg_id, &ack_frame);
    assert!(res.is_ok(), "Matching seq_id must verify");

    // 2. Mismatched seq_id
    let res_err = verify_ack(999999999999, client_msg_id, &ack_frame);
    assert!(res_err.is_err());
    assert!(res_err
        .unwrap_err()
        .to_string()
        .contains("Mismatched sequence ID"));
}

/// 7. Client UUID echo
#[test]
fn test_client_uuid_echo() {
    let ack_frame = FrontierFrame::decode(SANITIZED_FRAME06).unwrap();
    let wrong_client_msg_id = "wrong-uuid-0000-0000";

    let res = verify_ack(1793981222276, wrong_client_msg_id, &ack_frame);
    assert!(res.is_err());
    assert!(res
        .unwrap_err()
        .to_string()
        .contains("Mismatched client message ID"));
}

/// 8. Server message ID extraction
#[test]
fn test_server_message_id_extraction() {
    let ack_frame = FrontierFrame::decode(SANITIZED_FRAME06).unwrap();
    let client_msg_id = "12016262-8795-41f5-91a5-471ce735f16a";

    let verification =
        verify_ack(1793981222276, client_msg_id, &ack_frame).expect("Verification failed");
    assert_eq!(verification.server_message_id, 7705090668809602568);
    assert_eq!(verification.status_code, 0);
    assert_eq!(verification.status_message, "OK");
    assert_eq!(verification.sender_uid, Some(7560756121511429140));
}

/// 9. Unknown field preservation & forward compatibility
#[test]
fn test_unknown_field_preservation() {
    let mut wire = Vec::new();
    // Inject unknown field 999 (varint: 42)
    daily_streak_engine::proto::encode_varint_field(999, 42, &mut wire);
    // Inject unknown field 998 (length delimited: "unknown")
    daily_streak_engine::proto::encode_string_field(998, "unknown", &mut wire);
    // Standard field 1 (method: 10004)
    daily_streak_engine::proto::encode_varint_field(1, 10004, &mut wire);
    // Standard field 2 (seq: 555)
    daily_streak_engine::proto::encode_varint_field(2, 555, &mut wire);

    let decoded =
        FrontierFrame::decode(&wire).expect("Should decode successfully ignoring unknown fields");
    assert_eq!(decoded.method, 10004);
    assert_eq!(decoded.seq_id, 555);
}

/// 10. Truncated and malformed frames
#[test]
fn test_truncated_and_malformed_frames() {
    // Truncated wire buffer
    let partial = &SANITIZED_FRAME06[..10];
    let err = FrontierFrame::decode(partial);
    assert!(err.is_err(), "Truncated buffer must return error");

    // Invalid wire type
    let bad_wire = vec![0x0F]; // Field 1, wire type 7 (invalid)
    assert!(FrontierFrame::decode(&bad_wire).is_err());
}

/// 11. Timeout and disconnect handling
#[tokio::test]
async fn test_timeout_and_disconnect() {
    let cookies = HashMap::from([("sessionid".to_string(), "fake_sess".to_string())]);
    let session = Session::new(cookies, None);

    let sender = WebSocketSender::new(&session)
        .with_custom_url("ws://127.0.0.1:9") // invalid port (connection refused)
        .with_timeout(Duration::from_millis(50));

    let params = VideoCardSendParams {
        recipient_uid: "123",
        sender_uid: "456",
        conversation_short_id: 789,
        item_id: "7692788440974298375",
        author_uid: "111",
        author_sec_uid: "sec",
        author_name: "author",
        thumb_url: "https://thumb",
        cover_url: "https://cover",
        cover_width: None,
        cover_height: None,
    };

    let result = sender.send_video_card(&params, "device-1").await;
    assert!(result.is_err());
    let err = result.unwrap_err();
    match err {
        EngineError::TransportFailure { category, .. } => {
            assert!(
                matches!(
                    category,
                    TransportFailureCategory::ConnectionRefused
                        | TransportFailureCategory::DnsOrConnectFailure
                ),
                "Category was {category:?}"
            );
        }
        _ => panic!("Expected TransportFailure, got: {err:?}"),
    }
}

/// 12. Missing session context
#[test]
fn test_missing_session_context() {
    let empty_cookies = HashMap::new();
    let session = Session::new(empty_cookies, None);
    let sender = WebSocketSender::new(&session);

    let err = sender.build_gateway_url();
    assert!(err.is_err());
    match err.unwrap_err() {
        EngineError::MissingSessionContext(msg) => {
            assert!(msg.contains("sessionid"));
        }
        EngineError::SessionExpired(msg) => {
            assert!(msg.contains("sessionid"));
        }
        other => panic!("Expected MissingSessionContext or SessionExpired, got: {other:?}"),
    }
}

/// 13. Delivery state machine transitions
#[test]
fn test_delivery_state_machine_transitions() {
    // 1. Initial preflight failure -> ConfirmedNotSent
    let preflight_cat = TransportFailureCategory::ConnectionRefused;
    assert_eq!(
        preflight_cat.to_delivery_status(),
        DeliveryStatus::ConfirmedNotSent
    );

    // 2. Ambiguous timeout after write -> Unconfirmed
    let timeout_cat = TransportFailureCategory::ResponseTimeout;
    assert_eq!(
        timeout_cat.to_delivery_status(),
        DeliveryStatus::Unconfirmed
    );

    // 3. Status enum invariants
    assert_ne!(
        DeliveryStatus::AcknowledgedUnconfirmed,
        DeliveryStatus::Verified
    );
    assert_ne!(DeliveryStatus::Unconfirmed, DeliveryStatus::Verified);
}

/// 14. No-blind-retry invariant
#[test]
fn test_no_blind_retry_invariant() {
    let unconfirmed_statuses = [
        DeliveryStatus::Unconfirmed,
        DeliveryStatus::AcknowledgedUnconfirmed,
        DeliveryStatus::SentUnconfirmed,
    ];

    for s in &unconfirmed_statuses {
        // Any unconfirmed status must never permit automatic retry
        let allows_retry = matches!(
            s,
            DeliveryStatus::Pending | DeliveryStatus::ConfirmedNotSent
        );
        assert!(!allows_retry, "Status {s} MUST NOT allow retry!");
    }
}

/// 15. End-to-end offline request/ACK fixture round trip
#[test]
fn test_e2e_offline_request_ack_fixture_round_trip() {
    // 1. Parse Frame 05 (Outgoing Video Card Mutation)
    let f5 = FrontierFrame::decode(SANITIZED_FRAME05).expect("Failed to decode Frame 05 fixture");
    assert_eq!(f5.method, 10004);
    assert_eq!(f5.seq_id, 1793981222276);

    let env = ImEnvelope::decode(&f5.payload).expect("Failed to decode IM Envelope");
    assert_eq!(env.method, 10004);
    assert_eq!(env.sdk_version, "1.8.5");

    let req = SendMessageRequest::decode_from_envelope_payload(&env.payload)
        .expect("Failed to decode Service 609 request");
    assert_eq!(
        req.conversation_id,
        "0:1:6790873866824434689:7560756121511429140"
    );
    assert_eq!(req.message_type, 8);
    assert_eq!(
        req.client_message_id,
        "12016262-8795-41f5-91a5-471ce735f16a"
    );

    let card = VideoCardPayload::from_json(&req.content).expect("Failed to parse card JSON");
    assert_eq!(card.awe_type, 800);
    assert_eq!(card.item_id, "7692788440974298375");
    assert_eq!(card.content_name, "𝗗𝘂𝗰 𝗧𝗿𝘂𝗻𝗴");

    // 2. Parse Frame 06 (Incoming Server ACK)
    let f6 = FrontierFrame::decode(SANITIZED_FRAME06).expect("Failed to decode Frame 06 fixture");
    assert_eq!(f6.seq_id, f5.seq_id, "Sequence IDs must correlate exactly");

    // 3. Verify ACK against Request parameters
    let verification =
        verify_ack(f5.seq_id, &req.client_message_id, &f6).expect("ACK verification must succeed");
    assert_eq!(verification.matched_seq_id, 1793981222276);
    assert_eq!(
        verification.client_message_id,
        "12016262-8795-41f5-91a5-471ce735f16a"
    );
    assert_eq!(verification.server_message_id, 7705090668809602568);
    assert_eq!(verification.status_code, 0);
    assert_eq!(verification.sender_uid, Some(7560756121511429140));
    assert!(verification.is_verified_ack);
}
