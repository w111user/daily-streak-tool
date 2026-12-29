use daily_streak_engine::conversation::ConversationClient;
use daily_streak_engine::proto::{
    decode_get_by_conversation_response, encode_length_delimited_field, encode_string_field,
    encode_tag, encode_varint, encode_varint_field, WIRE_END_GROUP, WIRE_START_GROUP,
};
use daily_streak_engine::types::EngineError;

/// Real-world failing response from SmartBox 2 during Phase 2D.2 (sanitized log ID)
fn get_phase2d2_error_fixture() -> Vec<u8> {
    let mut buf = Vec::new();
    // Field 3 (varint): status_code = 500
    encode_varint_field(3, 500, &mut buf);
    // Field 4 (string): status_msg
    encode_string_field(
        4,
        r#"failed to decode Protobuf message: Request.sequence_id: invalid wire type: LengthDelimited (expected Varint):"0:1:6790873866824434689:7560756121511429140""#,
        &mut buf,
    );
    // Field 7 (string): logid
    encode_string_field(7, "20261107214138BD696C007A60169D9A60", &mut buf);
    buf
}

#[test]
fn test_01_phase2d2_failing_response_structure_reports_api_error() {
    let fixture = get_phase2d2_error_fixture();
    let result = decode_get_by_conversation_response(&fixture);
    assert!(result.is_err(), "Expected error for status_code 500");
    match result {
        Err(EngineError::Internal(msg)) => {
            assert!(
                msg.contains("500"),
                "Error should report status_code 500: {msg}"
            );
            assert!(
                msg.contains("Request.sequence_id"),
                "Error should contain server error message: {msg}"
            );
        }
        other => panic!("Unexpected result: {other:?}"),
    }
}

#[test]
fn test_02_normal_conversation_history_response() {
    // Normal response in IMResponseEnvelope with status_code 0
    let mut msg_buf = Vec::new();
    encode_string_field(1, "0:1:100:200", &mut msg_buf);
    encode_varint_field(3, 123456789, &mut msg_buf);
    encode_varint_field(4, 1794050000000, &mut msg_buf);
    encode_varint_field(6, 1, &mut msg_buf); // text
    encode_varint_field(7, 100, &mut msg_buf);
    encode_string_field(8, "hello world", &mut msg_buf);

    let mut body = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut body);

    let mut env = Vec::new();
    encode_varint_field(1, 204, &mut env);
    encode_varint_field(2, 1001, &mut env);
    encode_varint_field(3, 0, &mut env); // status_code 0 = OK
    encode_string_field(4, "OK", &mut env);
    encode_length_delimited_field(6, &body, &mut env);

    let messages = decode_get_by_conversation_response(&env).expect("decode normal");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].conversation_id, "0:1:100:200");
    assert_eq!(messages[0].server_message_id, 123456789);
    assert_eq!(messages[0].content, "hello world");
}

#[test]
fn test_03_native_video_card_message_record() {
    let mut ext_buf = Vec::new();
    let mut entry1 = Vec::new();
    encode_string_field(1, "s:client_message_id", &mut entry1);
    encode_string_field(2, "ff4ee0c7-e799-48d1-8b58-184a170ee71d", &mut entry1);
    encode_length_delimited_field(1, &entry1, &mut ext_buf);

    let mut msg_buf = Vec::new();
    encode_string_field(
        1,
        "0:1:6790873866824434689:7560756121511429140",
        &mut msg_buf,
    );
    encode_varint_field(3, 7705419313172186644, &mut msg_buf);
    encode_varint_field(4, 1794057736932, &mut msg_buf);
    encode_varint_field(6, 8, &mut msg_buf); // message_type = 8
    encode_varint_field(7, 7560756121511429140, &mut msg_buf);
    encode_string_field(
        8,
        r#"{"aweType":800,"itemId":"7657120027820264711"}"#,
        &mut msg_buf,
    );
    encode_length_delimited_field(9, &ext_buf, &mut msg_buf);

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode video card");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].message_type, 8);
    assert_eq!(messages[0].server_message_id, 7705419313172186644);
    assert_eq!(
        messages[0].client_message_id.as_deref(),
        Some("ff4ee0c7-e799-48d1-8b58-184a170ee71d")
    );
    assert!(messages[0].content.contains("7657120027820264711"));
}

#[test]
fn test_04_unknown_length_delimited_fields() {
    let mut msg_buf = Vec::new();
    encode_string_field(1, "0:1:100:200", &mut msg_buf);
    // Unknown field 88 (length-delimited)
    encode_string_field(88, "unrecognized metadata", &mut msg_buf);
    encode_varint_field(3, 999, &mut msg_buf);
    // Unknown field 99 (length-delimited)
    encode_length_delimited_field(99, &[0xDE, 0xAD, 0xBE, 0xEF], &mut msg_buf);

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode with unknown fields");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].server_message_id, 999);
}

#[test]
fn test_05_unknown_group_fields_skipped_cleanly() {
    let mut msg_buf = Vec::new();
    encode_string_field(1, "0:1:100:200", &mut msg_buf);

    // Group field 10: Start group (wire type 3)
    encode_tag(10, WIRE_START_GROUP, &mut msg_buf);
    // Inner fields inside group 10
    encode_varint_field(1, 42, &mut msg_buf);
    encode_string_field(2, "nested inside group", &mut msg_buf);
    // Group field 10: End group (wire type 4)
    encode_tag(10, WIRE_END_GROUP, &mut msg_buf);

    encode_varint_field(3, 8888, &mut msg_buf);

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode with group");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].server_message_id, 8888);
}

#[test]
fn test_06_nested_groups_and_mismatched_end_group_handling() {
    let mut msg_buf = Vec::new();
    encode_string_field(1, "0:1:100:200", &mut msg_buf);

    // Group 10 start
    encode_tag(10, WIRE_START_GROUP, &mut msg_buf);
    // Group 20 start inside 10
    encode_tag(20, WIRE_START_GROUP, &mut msg_buf);
    encode_varint_field(1, 100, &mut msg_buf);
    // Group 20 end
    encode_tag(20, WIRE_END_GROUP, &mut msg_buf);
    // Group 10 end
    encode_tag(10, WIRE_END_GROUP, &mut msg_buf);

    encode_varint_field(3, 7777, &mut msg_buf);

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("nested groups");
    assert_eq!(messages.len(), 1);
    assert_eq!(messages[0].server_message_id, 7777);

    // Now test mismatched end group (start 10, end 99)
    let mut bad_buf = Vec::new();
    encode_tag(10, WIRE_START_GROUP, &mut bad_buf);
    encode_tag(99, WIRE_END_GROUP, &mut bad_buf);
    let mut bad_resp = Vec::new();
    encode_length_delimited_field(2, &bad_buf, &mut bad_resp);

    let err = decode_get_by_conversation_response(&bad_resp);
    assert!(err.is_err(), "Expected error on mismatched end group");
}

#[test]
fn test_07_truncated_payloads() {
    // Truncated length-delimited field
    let truncated_len_delim = vec![0x12, 0x10, 0x01, 0x02]; // claimed length 16, only 2 provided
    assert!(decode_get_by_conversation_response(&truncated_len_delim).is_err());

    // Truncated varint
    let truncated_varint = vec![0x08, 0x80]; // continuation bit set with no following byte
    assert!(decode_get_by_conversation_response(&truncated_varint).is_err());

    // Truncated group (start without end)
    let mut truncated_group = Vec::new();
    encode_tag(10, WIRE_START_GROUP, &mut truncated_group);
    encode_varint_field(1, 5, &mut truncated_group);
    // Missing end group tag
    assert!(decode_get_by_conversation_response(&truncated_group).is_err());
}

#[test]
fn test_08_invalid_field_numbers() {
    // Tag with field number 0: (0 << 3) | 0 = 0x00
    let zero_field = vec![0x00, 0x01];
    let err = decode_get_by_conversation_response(&zero_field);
    assert!(err.is_err(), "Field number 0 must be rejected");
}

#[test]
fn test_09_length_overflow_and_boundary_handling() {
    // Length-delimited field claiming 1000 bytes with only 5 available
    let mut buf = Vec::new();
    encode_tag(2, 2, &mut buf);
    encode_varint(1000, &mut buf);
    buf.extend_from_slice(&[1, 2, 3, 4, 5]);

    assert!(decode_get_by_conversation_response(&buf).is_err());
}

#[test]
fn test_10_empty_message_history() {
    assert_eq!(decode_get_by_conversation_response(&[]).unwrap().len(), 0);

    // Envelope with status 0 but empty payload
    let mut env = Vec::new();
    encode_varint_field(1, 204, &mut env);
    encode_varint_field(3, 0, &mut env);
    encode_string_field(4, "OK", &mut env);
    encode_length_delimited_field(6, &[], &mut env);

    let messages = decode_get_by_conversation_response(&env).unwrap();
    assert_eq!(messages.len(), 0);
}

#[test]
fn test_11_multiple_records_in_single_response() {
    let mut resp = Vec::new();
    for i in 1..=5 {
        let mut msg_buf = Vec::new();
        encode_string_field(1, "0:1:100:200", &mut msg_buf);
        encode_varint_field(3, 1000 + i, &mut msg_buf);
        encode_varint_field(4, 1794050000000 + i * 1000, &mut msg_buf);
        encode_varint_field(6, 1, &mut msg_buf);
        encode_varint_field(7, 100, &mut msg_buf);
        encode_string_field(8, &format!("message {i}"), &mut msg_buf);

        encode_length_delimited_field(2, &msg_buf, &mut resp);
    }

    let messages = decode_get_by_conversation_response(&resp).expect("multiple messages");
    assert_eq!(messages.len(), 5);
    for (idx, m) in messages.iter().enumerate() {
        assert_eq!(m.server_message_id, 1001 + idx as u64);
        assert_eq!(m.content, format!("message {}", idx + 1));
    }
}

#[test]
fn test_12_phase2d2_transaction_identity_reconciliation() {
    // Authoritative transaction parameters from Phase 2D.2
    let expected_server_msg_id = 7705419313172186644u64;
    let expected_client_msg_id = "ff4ee0c7-e799-48d1-8b58-184a170ee71d";
    let expected_item_id = "7657120027820264711";
    let expected_sender_uid = 7560756121511429140u64;
    let expected_conv_id = "0:1:6790873866824434689:7560756121511429140";
    let min_create_time_ms = 1794050000000u64;

    // Construct response containing exact Phase 2D.2 message
    let mut ext_buf = Vec::new();
    let mut kv = Vec::new();
    encode_string_field(1, "s:client_message_id", &mut kv);
    encode_string_field(2, expected_client_msg_id, &mut kv);
    encode_length_delimited_field(1, &kv, &mut ext_buf);

    let mut msg_buf = Vec::new();
    encode_string_field(1, expected_conv_id, &mut msg_buf);
    encode_varint_field(3, expected_server_msg_id, &mut msg_buf);
    encode_varint_field(4, 1794057736932, &mut msg_buf);
    encode_varint_field(6, 8, &mut msg_buf); // message_type = 8
    encode_varint_field(7, expected_sender_uid, &mut msg_buf);
    encode_string_field(
        8,
        &format!(r#"{{"aweType":800,"itemId":"{expected_item_id}"}}"#),
        &mut msg_buf,
    );
    encode_length_delimited_field(9, &ext_buf, &mut msg_buf);

    let mut resp = Vec::new();
    encode_length_delimited_field(2, &msg_buf, &mut resp);

    let messages = decode_get_by_conversation_response(&resp).expect("decode transaction");
    assert_eq!(messages.len(), 1);

    // Exact reconciliation verification
    let verified = ConversationClient::find_verified_message(
        &messages,
        expected_client_msg_id,
        expected_sender_uid,
        min_create_time_ms,
    );

    assert!(
        verified.is_some(),
        "Message must reconcile with exact identity matches"
    );
    let vmsg = verified.unwrap();
    assert_eq!(vmsg.server_message_id, expected_server_msg_id);
    assert_eq!(
        vmsg.client_message_id.as_deref(),
        Some(expected_client_msg_id)
    );
    assert_eq!(vmsg.sender_uid, expected_sender_uid);
    assert_eq!(vmsg.message_type, 8);
    assert!(vmsg.content.contains(expected_item_id));

    // Negative verification: wrong sender UID
    let wrong_sender = ConversationClient::find_verified_message(
        &messages,
        expected_client_msg_id,
        9999999999,
        min_create_time_ms,
    );
    assert!(wrong_sender.is_none(), "Must reject mismatched sender UID");

    // Negative verification: wrong client UUID
    let wrong_client = ConversationClient::find_verified_message(
        &messages,
        "00000000-0000-0000-0000-000000000000",
        expected_sender_uid,
        min_create_time_ms,
    );
    assert!(wrong_client.is_none(), "Must reject mismatched client UUID");

    // Negative verification: timestamp before execution window
    let too_old = ConversationClient::find_verified_message(
        &messages,
        expected_client_msg_id,
        expected_sender_uid,
        1795000000000,
    );
    assert!(
        too_old.is_none(),
        "Must reject timestamps outside execution window"
    );
}

#[test]
fn test_13_real_raw_get_messages_resp() {
    let raw_hex = "18f403226c6661696c656420746f206465636f64652050726f746f627566206d6573736167653a20526571756573742e73657175656e63655f69643a20696e76616c6964207769726520747970653a204c656e67746844656c696d697465642028657870656374656420566172696e74293a2232303236313130373231343133384244363936433030374136303136394439413630";
    let bytes: Vec<u8> = (0..raw_hex.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&raw_hex[i..i + 2], 16).unwrap())
        .collect();
    let res = decode_get_by_conversation_response(&bytes);
    assert!(res.is_err(), "Expected error for binary 500 envelope");
    match res {
        Err(EngineError::Internal(msg)) => {
            assert!(msg.contains("500"), "Must report 500 status code: {msg}");
            assert!(
                msg.contains("Request.sequence_id"),
                "Must report server error details: {msg}"
            );
        }
        other => panic!("Unexpected result: {other:?}"),
    }
}

#[test]
fn test_14_json_error_response_handling() {
    let json_error = br#"{"cmd":null,"sequence_id":null,"status_code":500,"error_desc":"failed to decode Protobuf message: Request.sequence_id: invalid wire type: LengthDelimited (expected Varint)"}"#;
    let res = decode_get_by_conversation_response(json_error);
    assert!(res.is_err(), "Expected error for JSON 500 error response");
    match res {
        Err(EngineError::Internal(msg)) => {
            assert!(msg.contains("500"), "Must report 500 status code: {msg}");
            assert!(
                msg.contains("Request.sequence_id"),
                "Must report server error details: {msg}"
            );
        }
        other => panic!("Unexpected result: {other:?}"),
    }
}

#[test]
fn test_15_json_success_response_with_messages() {
    let json_success = br#"{
        "status_code": 0,
        "messages": [
            {
                "conversation_id": "0:1:6790873866824434689:7560756121511429140",
                "server_message_id": 7705419313172186644,
                "create_time": 1794057736932,
                "message_type": 8,
                "sender": 7560756121511429140,
                "content": "{\"aweType\":800,\"itemId\":\"7657120027820264711\"}",
                "client_message_id": "ff4ee0c7-e799-48d1-8b58-184a170ee71d"
            }
        ]
    }"#;
    let res = decode_get_by_conversation_response(json_success);
    assert!(res.is_ok(), "JSON success response should decode cleanly");
    let msgs = res.unwrap();
    assert_eq!(msgs.len(), 1);
    assert_eq!(msgs[0].server_message_id, 7705419313172186644);
    assert_eq!(
        msgs[0].client_message_id.as_deref(),
        Some("ff4ee0c7-e799-48d1-8b58-184a170ee71d")
    );
}
