use daily_streak_engine::proto::{
    decode_combo_conversations, decode_get_by_conversation_response,
    encode_get_by_user_combo_request,
};
use daily_streak_engine::session::Session;
use std::collections::HashMap;

const COMBO_WIRE_FIXTURE: &[u8] = include_bytes!("fixtures/combo_cursor_test.bin");

#[test]
fn test_encode_get_by_user_combo_request_envelope() {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "dummy_session".to_string());
    cookies.insert("s_v_web_id".to_string(), "verify_test_123".to_string());
    cookies.insert("msToken".to_string(), "ms_token_test".to_string());
    cookies.insert("device_id".to_string(), "7656371827538658836".to_string());

    let session = Session::new(cookies, Some("Mozilla/5.0 (Custom UA)".to_string()));
    let bytes =
        encode_get_by_user_combo_request(1794145000000000, 50, "7656371827538658836", &session);

    assert!(!bytes.is_empty());
    // Byte 0..3: Field 1 (cmd) = 204
    assert_eq!(bytes[0], 0x08);
    assert_eq!(bytes[1], 0xcc);
    assert_eq!(bytes[2], 0x01);

    // Field 2 (seq_id) = 10013
    assert_eq!(bytes[3], 0x10);
    assert_eq!(bytes[4], 0x9d);
    assert_eq!(bytes[5], 0x4e);

    // Check presence of sdk_version 1.8.5
    let raw_str = String::from_utf8_lossy(&bytes);
    assert!(raw_str.contains("1.8.5"));
    assert!(raw_str.contains("feffaa1:master"));
    assert!(raw_str.contains("7656371827538658836"));
    assert!(raw_str.contains("verify_test_123"));
    assert!(raw_str.contains("ms_token_test"));
    assert!(raw_str.contains("Mozilla/5.0 (Custom UA)"));
}

#[test]
fn test_decode_combo_conversations_from_real_wire_capture() {
    let current_user_uid = Some(7560756121511429140u64);
    let convs = decode_combo_conversations(COMBO_WIRE_FIXTURE, current_user_uid)
        .expect("Failed to decode conversations from wire capture");

    assert_eq!(
        convs.len(),
        15,
        "Expected exactly 15 conversations in wire capture"
    );

    // Verify huylong276 conversation is present
    let huylong_conv = convs
        .iter()
        .find(|c| c.participant_uid == "6790873866824434689")
        .expect("Expected @huylong276 (6790873866824434689) in conversations");

    assert_eq!(
        huylong_conv.conversation_id,
        "0:1:6790873866824434689:7560756121511429140"
    );
    assert!(huylong_conv.read_index > 0);
    assert!(huylong_conv.max_index >= huylong_conv.read_index);
    assert!(huylong_conv.last_message_timestamp > 0);
}

#[test]
fn test_decode_messages_from_real_wire_capture() {
    let messages = decode_get_by_conversation_response(COMBO_WIRE_FIXTURE)
        .expect("Failed to decode messages from wire capture");

    assert_eq!(
        messages.len(),
        24,
        "Expected exactly 24 messages in wire capture window"
    );

    // Verify huylong276 message from 2026-11-08 batch
    let huylong_msg = messages
        .iter()
        .find(|m| m.server_message_id == 7705795579834893876)
        .expect("Expected huylong276 message with SMID 7705795579834893876");

    assert_eq!(
        huylong_msg.conversation_id,
        "0:1:6790873866824434689:7560756121511429140"
    );
    assert_eq!(
        huylong_msg.message_type, 8,
        "Expected message_type 8 (Video Card)"
    );
    assert!(huylong_msg.content.contains("\"aweType\":800"));
    assert!(huylong_msg.content.contains("7657120027820264711"));

    // Verify trunghthanh7 message from 2026-11-08 batch
    let trungh_msg = messages
        .iter()
        .find(|m| m.server_message_id == 7705795831544727041)
        .expect("Expected trunghthanh7 message with SMID 7705795831544727041");

    assert_eq!(trungh_msg.message_type, 8);
    assert!(trungh_msg.content.contains("7657120027820264711"));
}

#[test]
fn test_conversation_id_filtering() {
    let target_cid = "0:1:6790873866824434689:7560756121511429140";
    let mut messages =
        decode_get_by_conversation_response(COMBO_WIRE_FIXTURE).expect("Failed to decode messages");

    messages.retain(|m| m.conversation_id == target_cid);
    assert_eq!(
        messages.len(),
        2,
        "Expected 2 messages in huylong276 conversation"
    );
    for m in &messages {
        assert_eq!(m.conversation_id, target_cid);
    }
}

#[test]
fn test_decode_full_combo_response_capture() {
    if let Ok(bytes) = std::fs::read("/tmp/combo_cursor_0.bin") {
        let convs_res = decode_combo_conversations(&bytes, Some(7560756121511429140));
        println!(
            "cursor 0 convs result: {:?}",
            convs_res.as_ref().map(|c| c.len())
        );
        if let Err(ref e) = convs_res {
            println!("cursor 0 convs error: {:?}", e);
        }
    }
    if let Ok(bytes) = std::fs::read("/tmp/get_by_user_combo_response.bin") {
        let convs_res = decode_combo_conversations(&bytes, Some(7560756121511429140));
        println!(
            "Full combo convs result: {:?}",
            convs_res.as_ref().map(|c| c.len())
        );
        if let Err(ref e) = convs_res {
            println!("Full combo convs error: {:?}", e);
        }

        let msgs_res = decode_get_by_conversation_response(&bytes);
        println!(
            "Full combo msgs result: {:?}",
            msgs_res.as_ref().map(|m| m.len())
        );
        if let Err(ref e) = msgs_res {
            println!("Full combo msgs error: {:?}", e);
        }
    }
}
