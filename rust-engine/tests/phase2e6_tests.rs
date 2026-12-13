use daily_streak_engine::proto::{
    decode_get_by_conversation_response, encode_get_by_conversation_request,
    encode_length_delimited_field, encode_string_field, encode_varint_field,
};
use daily_streak_engine::types::ImMessage;
use std::collections::HashSet;

#[test]
fn test_01_encode_get_by_conversation_request() {
    let cid = "0:1:7243283608315560966:7560756121511429140";
    let cursor = 1794200000000000u64;
    let limit = 15u32;

    let bytes = encode_get_by_conversation_request(cid, cursor, limit);
    assert!(!bytes.is_empty());

    // Tag 1 (varint 1) -> 0x08, 0x01
    assert_eq!(bytes[0], 0x08);
    assert_eq!(bytes[1], 0x01);

    // Tag 2 (string cid) -> 0x12, length, bytes
    assert_eq!(bytes[2], 0x12);
    assert_eq!(bytes[3], cid.len() as u8);
}

#[test]
fn test_02_decode_microsecond_incident_timestamp() {
    // Incident timestamp from Phase 2E.5: 1794200680470918 (microseconds)
    let incident_micros = 1794200680470918u64;
    let incident_millis = 1794200680470u64;

    let mut msg_buf = Vec::new();
    encode_string_field(
        1,
        "0:1:7243283608315560966:7560756121511429140",
        &mut msg_buf,
    );
    encode_varint_field(3, 7706033229488850450, &mut msg_buf);
    encode_varint_field(4, incident_micros, &mut msg_buf);
    encode_varint_field(6, 8, &mut msg_buf); // message_type = 8
    encode_varint_field(7, 7560756121511429140, &mut msg_buf);
    encode_string_field(
        8,
        r#"{"aweType":800,"itemId":"7657120027820264711","authorName":"test"}"#,
        &mut msg_buf,
    );

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode response");
    assert_eq!(messages.len(), 1);

    let msg = &messages[0];
    assert_eq!(msg.server_message_id, 7706033229488850450);
    assert_eq!(msg.create_time_us, incident_micros);
    assert_eq!(msg.create_time_ms, incident_millis);

    // Seconds representation
    let seconds = msg.create_time_us as f64 / 1_000_000.0;
    assert!((seconds - 1794200680.470918).abs() < 1e-6);
}

#[test]
fn test_03_decode_legacy_millisecond_timestamp() {
    // 13-digit millisecond timestamp (1731000000000)
    let millis = 1731000000000u64;
    let expected_micros = 1731000000000000u64;

    let mut msg_buf = Vec::new();
    encode_string_field(1, "0:1:100:200", &mut msg_buf);
    encode_varint_field(3, 999999, &mut msg_buf);
    encode_varint_field(4, millis, &mut msg_buf);
    encode_varint_field(6, 7, &mut msg_buf);
    encode_varint_field(7, 100, &mut msg_buf);
    encode_string_field(8, "test text", &mut msg_buf);

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode legacy");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].create_time_ms, millis);
    assert_eq!(messages[0].create_time_us, expected_micros);
}

#[test]
fn test_04_type8_videocard_payload_validation() {
    let mut msg_buf = Vec::new();
    encode_string_field(
        1,
        "0:1:7243283608315560966:7560756121511429140",
        &mut msg_buf,
    );
    encode_varint_field(3, 7706033229488850450, &mut msg_buf);
    encode_varint_field(4, 1794200680470918, &mut msg_buf);
    encode_varint_field(6, 8, &mut msg_buf);
    encode_varint_field(7, 7560756121511429140, &mut msg_buf);
    encode_string_field(
        8,
        r#"{"aweType":800,"itemId":"7657120027820264711","content_title":"AOV clip"}"#,
        &mut msg_buf,
    );

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode video card");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].message_type, 8);

    let val: serde_json::Value = serde_json::from_str(&messages[0].content).expect("json content");
    assert_eq!(val.get("aweType").and_then(|x| x.as_u64()), Some(800));
    assert_eq!(
        val.get("itemId").and_then(|x| x.as_str()),
        Some("7657120027820264711")
    );
}

#[test]
fn test_05_duplicate_smid_elimination() {
    let mut messages: Vec<ImMessage> = Vec::new();
    let mut seen_smids = HashSet::new();

    let smids = [
        7706033229488850450u64,
        7706033229488850450u64,
        7706033229488850451u64,
    ];
    for &smid in &smids {
        if seen_smids.insert(smid) {
            messages.push(ImMessage {
                conversation_id: "0:1:100:200".to_string(),
                server_message_id: smid,
                create_time_us: 1794200680470918,
                create_time_ms: 1794200680470,
                message_type: 8,
                sender_uid: 100,
                content: "{}".to_string(),
                client_message_id: None,
            });
        }
    }

    assert_eq!(messages.len(), 2);
    assert_eq!(messages[0].server_message_id, 7706033229488850450);
    assert_eq!(messages[1].server_message_id, 7706033229488850451);
}

#[test]
fn test_06_exact_conversation_id_filtering() {
    let target_cid = "0:1:7243283608315560966:7560756121511429140";
    let other_cid = "0:1:1111111111111111111:7560756121511429140";

    let mut messages = vec![
        ImMessage {
            conversation_id: other_cid.to_string(),
            server_message_id: 1,
            create_time_us: 1794200600000000,
            create_time_ms: 1794200600000,
            message_type: 8,
            sender_uid: 7560756121511429140,
            content: "{}".to_string(),
            client_message_id: None,
        },
        ImMessage {
            conversation_id: target_cid.to_string(),
            server_message_id: 7706033229488850450,
            create_time_us: 1794200680470918,
            create_time_ms: 1794200680470,
            message_type: 8,
            sender_uid: 7560756121511429140,
            content: "{}".to_string(),
            client_message_id: None,
        },
    ];

    messages.retain(|m| m.conversation_id == target_cid);
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].conversation_id, target_cid);
    assert_eq!(messages[0].server_message_id, 7706033229488850450);
}
