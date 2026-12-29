use daily_streak_engine::proto::{
    decode_combo_conversations_page, encode_length_delimited_field, encode_string_field,
    encode_varint_field, ComboConversationsPage,
};
use daily_streak_engine::types::DiscoveredConversation;

#[test]
fn test_01_combo_page_tracks_tag9_and_tag2_counts() {
    let mut conv_buf = Vec::new();
    encode_string_field(4, "0:1:111111:7560756121511429140", &mut conv_buf);
    encode_varint_field(7, 1794200000000000, &mut conv_buf);

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 1, &mut inbox_body); // has_more = true
    encode_varint_field(5, 1794200000000000, &mut inbox_body);
    encode_length_delimited_field(9, &conv_buf, &mut inbox_body);

    let mut field_204 = Vec::new();
    encode_length_delimited_field(1, &inbox_body, &mut field_204);

    let mut envelope = Vec::new();
    encode_length_delimited_field(204, &field_204, &mut envelope);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &envelope, &mut resp);

    let page = decode_combo_conversations_page(&resp, Some(7560756121511429140))
        .expect("decode combo page");

    assert!(page.has_more);
    assert_eq!(page.next_cursor, 1794200000000000);
    assert_eq!(page.conversations.len(), 1);
    assert_eq!(page.tag9_count, 1);
    assert_eq!(page.tag2_count, 0);
}

#[test]
fn test_02_terminal_page_has_more_false() {
    let mut conv_buf = Vec::new();
    encode_string_field(4, "0:1:222222:7560756121511429140", &mut conv_buf);
    encode_varint_field(7, 1794237277099560, &mut conv_buf);

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 0, &mut inbox_body); // has_more = false (terminal page!)
    encode_varint_field(5, 1794237277099560, &mut inbox_body);
    encode_length_delimited_field(9, &conv_buf, &mut inbox_body);

    let mut field_204 = Vec::new();
    encode_length_delimited_field(1, &inbox_body, &mut field_204);

    let mut envelope = Vec::new();
    encode_length_delimited_field(204, &field_204, &mut envelope);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &envelope, &mut resp);

    let page = decode_combo_conversations_page(&resp, Some(7560756121511429140))
        .expect("decode terminal combo page");

    assert!(!page.has_more, "Terminal page must have has_more=false");
    assert_eq!(page.next_cursor, 1794237277099560);
    assert_eq!(page.conversations.len(), 1);
    assert_eq!(page.conversations[0].participant_uid, "222222");
}

#[test]
fn test_03_combo_page_json_serialization_preserves_counts() {
    let page = ComboConversationsPage {
        conversations: vec![DiscoveredConversation {
            conversation_id: "0:1:100:200".to_string(),
            participant_uid: "100".to_string(),
            last_message_timestamp: 1770000000,
            read_index: 5,
            max_index: 10,
            unread_count: 5,
        }],
        has_more: false,
        next_cursor: 1794237277099560,
        tag9_count: 1,
        tag2_count: 0,
    };

    let json_val = serde_json::to_value(&page).expect("serialize page");
    assert_eq!(json_val["has_more"], false);
    assert_eq!(json_val["next_cursor"], 1794237277099560u64);
    assert_eq!(json_val["tag9_count"], 1);
    assert_eq!(json_val["tag2_count"], 0);

    let decoded: ComboConversationsPage =
        serde_json::from_value(json_val).expect("deserialize page");
    assert_eq!(decoded, page);
}
