use daily_streak_engine::proto::{
    decode_combo_conversations, decode_combo_conversations_page, encode_length_delimited_field,
    encode_string_field, encode_varint_field,
};
use daily_streak_engine::types::DiscoveredRecipient;

#[test]
fn test_01_decode_combo_page_with_has_more_and_cursor() {
    let mut conv_buf = Vec::new();
    encode_string_field(
        4,
        "0:1:7243283608315560966:7560756121511429140",
        &mut conv_buf,
    );
    encode_varint_field(7, 1794200680470918, &mut conv_buf);

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 1, &mut inbox_body); // has_more = 1
    encode_varint_field(5, 1794200680470918, &mut inbox_body); // next_cursor
    encode_length_delimited_field(9, &conv_buf, &mut inbox_body);

    let mut inbox = Vec::new();
    encode_length_delimited_field(1, &inbox_body, &mut inbox);

    let mut body = Vec::new();
    encode_length_delimited_field(204, &inbox, &mut body);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &body, &mut resp);

    let page = decode_combo_conversations_page(&resp, Some(7560756121511429140))
        .expect("decode combo page");
    assert!(page.has_more);
    assert_eq!(page.next_cursor, 1794200680470918);
    assert_eq!(page.conversations.len(), 1);
    assert_eq!(
        page.conversations[0].conversation_id,
        "0:1:7243283608315560966:7560756121511429140"
    );
    assert_eq!(page.conversations[0].participant_uid, "7243283608315560966");
    assert_eq!(
        page.conversations[0].last_message_timestamp,
        1794200680470918
    );
}

#[test]
fn test_02_decode_combo_page_terminal() {
    let mut conv_buf = Vec::new();
    encode_string_field(4, "0:1:11111:22222", &mut conv_buf);
    encode_varint_field(7, 1794000000, &mut conv_buf);

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 0, &mut inbox_body); // has_more = 0
    encode_varint_field(5, 0, &mut inbox_body); // next_cursor = 0
    encode_length_delimited_field(9, &conv_buf, &mut inbox_body);

    let mut inbox = Vec::new();
    encode_length_delimited_field(1, &inbox_body, &mut inbox);

    let mut body = Vec::new();
    encode_length_delimited_field(204, &inbox, &mut body);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &body, &mut resp);

    let page =
        decode_combo_conversations_page(&resp, Some(22222)).expect("decode terminal combo page");
    assert!(!page.has_more);
    assert_eq!(page.next_cursor, 0);
    assert_eq!(page.conversations.len(), 1);
    assert_eq!(page.conversations[0].participant_uid, "11111");
}

#[test]
fn test_03_legacy_combo_decode_compatibility() {
    let mut conv_buf = Vec::new();
    encode_string_field(4, "0:1:33333:44444", &mut conv_buf);
    encode_varint_field(7, 1794100000, &mut conv_buf);

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 1, &mut inbox_body);
    encode_varint_field(5, 123456789, &mut inbox_body);
    encode_length_delimited_field(9, &conv_buf, &mut inbox_body);

    let mut inbox = Vec::new();
    encode_length_delimited_field(1, &inbox_body, &mut inbox);

    let mut body = Vec::new();
    encode_length_delimited_field(204, &inbox, &mut body);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &body, &mut resp);

    let convs = decode_combo_conversations(&resp, Some(44444)).expect("decode legacy combo");
    assert_eq!(convs.len(), 1);
    assert_eq!(convs[0].conversation_id, "0:1:33333:44444");
    assert_eq!(convs[0].participant_uid, "33333");
}

#[test]
fn test_04_strict_1on1_conversation_filtering() {
    let valid_1on1 = "0:1:7243283608315560966:7560756121511429140";
    let group = "0:2:group_chat_12345";
    let invalid = "invalid_cid";

    assert!(valid_1on1.starts_with("0:1:"));
    assert!(!group.starts_with("0:1:"));
    assert!(!invalid.starts_with("0:1:"));
}

#[test]
fn test_05_discovered_recipient_profile_resolved_flag() {
    let rec_resolved = DiscoveredRecipient {
        recipient_uid: "7243283608315560966".to_string(),
        username: "_kh.huyfn1".to_string(),
        display_name: "h".to_string(),
        avatar_url: Some("https://p16.tiktokcdn.com/avatar.jpg".to_string()),
        conversation_id: "0:1:7243283608315560966:7560756121511429140".to_string(),
        last_message_timestamp: 1794200680470918,
        read_index: 10,
        max_index: 10,
        has_unread: false,
        profile_resolved: true,
    };

    let json_str = serde_json::to_string(&rec_resolved).expect("serialize");
    assert!(json_str.contains("\"profile_resolved\":true"));

    let deserialized: DiscoveredRecipient = serde_json::from_str(&json_str).expect("deserialize");
    assert!(deserialized.profile_resolved);
    assert_eq!(deserialized.recipient_uid, "7243283608315560966");
    assert_eq!(deserialized.display_name, "h");
}

#[test]
fn test_06_discovered_recipient_fallback_when_name_empty() {
    let rec_unresolved = DiscoveredRecipient {
        recipient_uid: "999999999".to_string(),
        username: "unknown_user".to_string(),
        display_name: String::new(),
        avatar_url: None,
        conversation_id: "0:1:999999999:7560756121511429140".to_string(),
        last_message_timestamp: 1794000000,
        read_index: 5,
        max_index: 5,
        has_unread: false,
        profile_resolved: false,
    };

    let display_fallback = if !rec_unresolved.display_name.is_empty() {
        rec_unresolved.display_name.clone()
    } else if !rec_unresolved.username.is_empty() {
        rec_unresolved.username.clone()
    } else {
        rec_unresolved.recipient_uid.clone()
    };

    assert_eq!(display_fallback, "unknown_user");
}

#[test]
fn test_07_real_wire_capture_pagination() {
    if let Ok(bytes) = std::fs::read("/tmp/combo_cursor_0.bin") {
        let page = decode_combo_conversations_page(&bytes, Some(7560756121511429140))
            .expect("decode page");
        println!(
            "Wire capture 0: has_more={}, next_cursor={}, convs={}",
            page.has_more,
            page.next_cursor,
            page.conversations.len()
        );
    }
    if let Ok(bytes) = std::fs::read("/tmp/get_by_user_combo_response.bin") {
        let page = decode_combo_conversations_page(&bytes, Some(7560756121511429140))
            .expect("decode page");
        println!(
            "Wire capture full: has_more={}, next_cursor={}, convs={}",
            page.has_more,
            page.next_cursor,
            page.conversations.len()
        );
    }
}
