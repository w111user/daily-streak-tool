use daily_streak_engine::proto::*;

#[test]
fn test_varint_roundtrip() {
    let test_cases = [0u64, 1, 127, 128, 255, 300, 16384, 1_000_000_000_000];
    for &val in &test_cases {
        let mut buf = Vec::new();
        encode_varint(val, &mut buf);

        let mut offset = 0;
        let decoded = decode_varint(&buf, &mut offset).expect("decode varint");
        assert_eq!(decoded, val);
        assert_eq!(offset, buf.len());
    }
}

#[test]
fn test_tag_encoding_decoding() {
    let mut buf = Vec::new();
    encode_tag(1, WIRE_VARINT, &mut buf);
    encode_tag(2, WIRE_LENGTH_DELIMITED, &mut buf);

    let mut offset = 0;
    let (field1, wire1) = decode_tag(&buf, &mut offset).unwrap().unwrap();
    assert_eq!(field1, 1);
    assert_eq!(wire1, WIRE_VARINT);

    let (field2, wire2) = decode_tag(&buf, &mut offset).unwrap().unwrap();
    assert_eq!(field2, 2);
    assert_eq!(wire2, WIRE_LENGTH_DELIMITED);

    assert_eq!(decode_tag(&buf, &mut offset).unwrap(), None);
}

#[test]
fn test_string_field_encoding_decoding() {
    let mut buf = Vec::new();
    encode_string_field(1, "hello tiktok", &mut buf);

    let mut offset = 0;
    let (field_num, wire_type) = decode_tag(&buf, &mut offset).unwrap().unwrap();
    assert_eq!(field_num, 1);
    assert_eq!(wire_type, WIRE_LENGTH_DELIMITED);

    let s = decode_string(&buf, &mut offset).expect("decode string");
    assert_eq!(s, "hello tiktok");
}

#[test]
fn test_decode_streaks_response() {
    let mut item_buf = Vec::new();
    encode_string_field(1, "0:1:111:222", &mut item_buf); // conv_id
    encode_varint_field(2, 42, &mut item_buf); // streak_count = 42
    encode_varint_field(3, 1731000000000, &mut item_buf); // expire_timestamp
    encode_varint_field(4, 1730000000000, &mut item_buf); // update_timestamp
    encode_varint_field(5, 1, &mut item_buf); // is_active = true

    let mut outer_buf = Vec::new();
    encode_varint_field(1, 0, &mut outer_buf); // status_code = 0
    encode_length_delimited_field(2, &item_buf, &mut outer_buf); // repeated item

    let streaks = decode_streaks_response(&outer_buf).expect("decode streaks");
    assert_eq!(streaks.len(), 1);
    assert_eq!(streaks[0].conversation_id, "0:1:111:222");
    assert_eq!(streaks[0].streak_count, 42);
    assert!(streaks[0].is_active);
}

#[test]
fn test_decode_im_messages_response() {
    let client_uuid = "a1b2c3d4-e5f6-7a8b-9c0d-1e2f3a4b5c6d";

    let mut ext_buf = Vec::new();
    let ext_str = format!("some_header:1,s:client_message_id:{client_uuid},other:2");
    ext_buf.extend_from_slice(ext_str.as_bytes());

    let mut msg_buf = Vec::new();
    encode_string_field(1, "0:1:111:222", &mut msg_buf);
    encode_varint_field(3, 987654321, &mut msg_buf); // server_message_id
    encode_varint_field(4, 1730500000000, &mut msg_buf); // create_time_ms
    encode_varint_field(6, 8, &mut msg_buf); // message_type = 8 (share video)
    encode_varint_field(7, 111, &mut msg_buf); // sender_uid = 111
    encode_string_field(8, r#"{"aweType":800,"itemId":"7123"}"#, &mut msg_buf);
    encode_length_delimited_field(9, &ext_buf, &mut msg_buf);

    let mut resp_buf = Vec::new();
    encode_varint_field(1, 0, &mut resp_buf);
    encode_length_delimited_field(2, &msg_buf, &mut resp_buf);

    let msgs = decode_get_by_conversation_response(&resp_buf).expect("decode msgs");
    assert_eq!(msgs.len(), 1);
    assert_eq!(msgs[0].conversation_id, "0:1:111:222");
    assert_eq!(msgs[0].server_message_id, 987654321);
    assert_eq!(msgs[0].message_type, 8);
    assert_eq!(msgs[0].sender_uid, 111);
    assert_eq!(msgs[0].client_message_id.as_deref(), Some(client_uuid));
}

#[test]
fn test_encode_send_video_message_request() {
    let req = encode_send_video_message_request(
        "0:1:100:200",
        "d8f370e5-7973-42e1-9556-c73db2f6236b",
        "7412345678901234567",
        "test_author",
        "awesome video",
    );
    assert!(!req.is_empty());

    // Basic verification of encoded fields
    let mut offset = 0;
    let (field1, _) = decode_tag(&req, &mut offset).unwrap().unwrap();
    assert_eq!(field1, 1);
    let conv_id = decode_string(&req, &mut offset).unwrap();
    assert_eq!(conv_id, "0:1:100:200");
}

#[test]
fn test_case_1_valid_successful_response_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(1, 0, &mut buf); // status_code = 0
    encode_varint_field(3, 7561234567890123456, &mut buf); // server_message_id
    encode_string_field(4, "d8f370e5-7973-42e1-9556-c73db2f6236b", &mut buf); // client_message_id

    let resp = decode_send_message_response(&buf).expect("synthetic decode success");
    assert_eq!(resp.status_code, Some(0));
    assert_eq!(resp.server_message_id, Some(7561234567890123456));
    assert_eq!(
        resp.client_message_id.as_deref(),
        Some("d8f370e5-7973-42e1-9556-c73db2f6236b")
    );
    assert!(resp.is_authoritative_success("d8f370e5-7973-42e1-9556-c73db2f6236b"));
    assert!(!resp.is_explicit_error());
}

#[test]
fn test_case_2_nonzero_api_status_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(1, 10001, &mut buf); // status_code = 10001 (error)
    encode_string_field(2, "User blocked or rate limited", &mut buf);
    encode_varint_field(3, 7561234567890123456, &mut buf); // server_message_id
    encode_string_field(4, "d8f370e5-7973-42e1-9556-c73db2f6236b", &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic decode nonzero status");
    assert_eq!(resp.status_code, Some(10001));
    assert_eq!(
        resp.error_msg.as_deref(),
        Some("User blocked or rate limited")
    );
    assert!(!resp.is_authoritative_success("d8f370e5-7973-42e1-9556-c73db2f6236b"));
    assert!(resp.is_explicit_error());
}

#[test]
fn test_case_3_nonzero_safety_check_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(1, 0, &mut buf);
    encode_varint_field(3, 7561234567890123456, &mut buf);
    encode_varint_field(6, 10002, &mut buf); // check_code = 10002
    encode_string_field(7, "Risk control triggered", &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic decode nonzero check");
    assert_eq!(resp.check_code, Some(10002));
    assert_eq!(
        resp.check_message.as_deref(),
        Some("Risk control triggered")
    );
    assert!(!resp.is_authoritative_success("d8f370e5-7973-42e1-9556-c73db2f6236b"));
    assert!(resp.is_explicit_error());
}

#[test]
fn test_case_4_missing_server_message_id_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(1, 0, &mut buf);
    encode_string_field(4, "d8f370e5-7973-42e1-9556-c73db2f6236b", &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic decode missing msg id");
    assert_eq!(resp.server_message_id, None);
    assert!(!resp.is_authoritative_success("d8f370e5-7973-42e1-9556-c73db2f6236b"));
}

#[test]
fn test_case_5_zero_server_message_id_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(1, 0, &mut buf);
    encode_varint_field(3, 0, &mut buf); // server_message_id = 0
    encode_string_field(4, "d8f370e5-7973-42e1-9556-c73db2f6236b", &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic decode zero msg id");
    assert!(!resp.is_authoritative_success("d8f370e5-7973-42e1-9556-c73db2f6236b"));
}

#[test]
fn test_case_6_malformed_protobuf_synthetic() {
    // Truncated length-delimited field: tag says 50 bytes, but buffer has only 4 bytes
    let mut buf = Vec::new();
    encode_tag(2, WIRE_LENGTH_DELIMITED, &mut buf);
    encode_varint(50, &mut buf);
    buf.extend_from_slice(&[1, 2, 3, 4]);

    let res = decode_send_message_response(&buf);
    assert!(res.is_err());
}

#[test]
fn test_case_7_unknown_protobuf_fields_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(99, 12345, &mut buf); // unknown field 99
    encode_string_field(100, "unknown string data", &mut buf); // unknown field 100
    encode_varint_field(1, 0, &mut buf);
    encode_varint_field(3, 7561234567890123456, &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic unknown fields skipped");
    assert_eq!(resp.server_message_id, Some(7561234567890123456));
    assert_eq!(resp.status_code, Some(0));
}

#[test]
fn test_case_8_unexpected_wire_types_synthetic() {
    let mut buf = Vec::new();
    // Field 3 with wire type LENGTH_DELIMITED instead of VARINT
    encode_tag(3, WIRE_LENGTH_DELIMITED, &mut buf);
    encode_varint(4, &mut buf);
    buf.extend_from_slice(&[1, 2, 3, 4]);
    encode_varint_field(1, 0, &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic unexpected wire type");
    // Field 3 was skipped due to wire type mismatch, so server_message_id is None
    assert_eq!(resp.server_message_id, None);
    assert!(!resp.is_authoritative_success("any-id"));
}

#[test]
fn test_case_9_nested_envelope_synthetic() {
    // Valid inner payload in field 5
    let mut inner = Vec::new();
    encode_varint_field(1, 0, &mut inner);
    encode_varint_field(3, 7561111111111111111, &mut inner);
    encode_string_field(4, "client-id-uuid", &mut inner);

    let mut outer = Vec::new();
    encode_varint_field(1, 100, &mut outer); // cmd
    encode_length_delimited_field(5, &inner, &mut outer); // body

    let resp = decode_send_message_response(&outer).expect("synthetic nested envelope");
    assert_eq!(resp.server_message_id, Some(7561111111111111111));
    assert!(resp.is_authoritative_success("client-id-uuid"));

    // Invalid inner payload (status = 500)
    let mut inner_err = Vec::new();
    encode_varint_field(1, 500, &mut inner_err);
    encode_string_field(2, "Internal server error", &mut inner_err);

    let mut outer_err = Vec::new();
    encode_length_delimited_field(5, &inner_err, &mut outer_err);

    let resp_err = decode_send_message_response(&outer_err).expect("synthetic nested error");
    assert_eq!(resp_err.status_code, Some(500));
    assert!(resp_err.is_explicit_error());
    assert!(!resp_err.is_authoritative_success("client-id-uuid"));
}

#[test]
fn test_case_10_json_error_response_synthetic() {
    let json_bytes = br#"{"status_code":10001,"message":"Access denied","check_code":5001}"#;
    let resp = decode_send_message_response(json_bytes).expect("synthetic json error");
    assert_eq!(resp.status_code, Some(10001));
    assert_eq!(resp.check_code, Some(5001));
    assert_eq!(resp.error_msg.as_deref(), Some("Access denied"));
    assert!(resp.is_explicit_error());
    assert!(!resp.is_authoritative_success("any-id"));
}

#[test]
fn test_case_11_mismatched_client_message_id_synthetic() {
    let mut buf = Vec::new();
    encode_varint_field(1, 0, &mut buf);
    encode_varint_field(3, 7561234567890123456, &mut buf);
    encode_string_field(4, "server-echoed-different-uuid", &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic client id mismatch");
    assert_eq!(resp.server_message_id, Some(7561234567890123456));
    // Expected client id does not match echoed client id -> must NOT be authoritative success!
    assert!(!resp.is_authoritative_success("my-outgoing-uuid"));
    // Matching client id succeeds
    assert!(resp.is_authoritative_success("server-echoed-different-uuid"));
}

#[test]
fn test_case_12_empty_response_body_synthetic() {
    let resp = decode_send_message_response(&[]).expect("synthetic empty response");
    assert_eq!(resp.server_message_id, None);
    assert_eq!(resp.status_code, None);
    assert!(!resp.is_authoritative_success("my-outgoing-uuid"));
    assert!(!resp.is_explicit_error());
}

#[test]
fn test_case_missing_status_code_is_not_plausible_acknowledgement_synthetic() {
    let mut buf = Vec::new();
    // Do NOT encode Field 1 (status_code is None)
    encode_varint_field(3, 7561234567890123456, &mut buf); // server_message_id
    encode_string_field(4, "d8f370e5-7973-42e1-9556-c73db2f6236b", &mut buf);

    let resp = decode_send_message_response(&buf).expect("synthetic decode missing status");
    assert_eq!(resp.status_code, None);
    assert_eq!(resp.server_message_id, Some(7561234567890123456));
    // Requirement 7: Do not assume missing status_code means success
    assert!(!resp.is_plausible_acknowledgement("d8f370e5-7973-42e1-9556-c73db2f6236b"));
}
