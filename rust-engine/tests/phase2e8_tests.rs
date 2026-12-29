use daily_streak_engine::proto::{
    decode_combo_conversations_page, encode_length_delimited_field, encode_string_field,
    encode_varint_field, ComboConversationsPage,
};
use daily_streak_engine::types::DiscoveredConversation;

#[test]
fn test_01_outer_field_204_tag_5_does_not_overwrite_inbox_next_cursor() {
    let mut conv_buf = Vec::new();
    // In Conversation, conversation_id is Tag 4, last_message_timestamp is Tag 7
    encode_string_field(
        4,
        "0:1:7243283608315560966:7560756121511429140",
        &mut conv_buf,
    );
    encode_varint_field(7, 1771401337534724, &mut conv_buf);

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 1, &mut inbox_body); // has_more = 1
                                                // The true backward conversation cursor inside Inbox 0 (Tag 5)
    encode_varint_field(5, 1771401337534724, &mut inbox_body);
    encode_length_delimited_field(9, &conv_buf, &mut inbox_body);

    let mut field_204 = Vec::new();
    // Field 204 contains Inbox 0 (Tag 1)
    encode_length_delimited_field(1, &inbox_body, &mut field_204);
    // Field 204 also contains its own Tag 5: last_pull_time / sync timestamp (future/newer)
    encode_varint_field(5, 1794200680470918, &mut field_204);

    let mut envelope = Vec::new();
    encode_length_delimited_field(204, &field_204, &mut envelope);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &envelope, &mut resp);

    let page = decode_combo_conversations_page(&resp, Some(7560756121511429140))
        .expect("decode combo page");

    assert!(page.has_more);
    // Crucial Phase 2E.8 invariant: outer Tag 5 must NOT overwrite inbox next_cursor!
    assert_eq!(page.next_cursor, 1771401337534724);
    assert_eq!(page.conversations.len(), 1);
    assert_eq!(page.conversations[0].participant_uid, "7243283608315560966");
}

#[test]
fn test_02_empty_conversations_fallback_to_messages_in_inbox() {
    // When Tag 9 (conversations) is empty, messages in Tag 2 should be used
    let mut msg_buf = Vec::new();
    // In IM message, conversation_id is Tag 1, create_time is Tag 4
    encode_string_field(1, "0:1:1234567890:7560756121511429140", &mut msg_buf);
    encode_varint_field(4, 1770000000000000, &mut msg_buf); // create_time

    let mut inbox_body = Vec::new();
    encode_varint_field(4, 1, &mut inbox_body);
    encode_varint_field(5, 1770000000000000, &mut inbox_body);
    // No Tag 9, but Tag 2 messages present
    encode_length_delimited_field(2, &msg_buf, &mut inbox_body);

    let mut field_204 = Vec::new();
    encode_length_delimited_field(1, &inbox_body, &mut field_204);

    let mut envelope = Vec::new();
    encode_length_delimited_field(204, &field_204, &mut envelope);

    let mut resp = Vec::new();
    encode_length_delimited_field(6, &envelope, &mut resp);

    let page = decode_combo_conversations_page(&resp, Some(7560756121511429140))
        .expect("decode fallback page");

    assert!(page.has_more);
    assert_eq!(page.next_cursor, 1770000000000000);
    assert_eq!(page.conversations.len(), 1);
    assert_eq!(
        page.conversations[0].conversation_id,
        "0:1:1234567890:7560756121511429140"
    );
    assert_eq!(page.conversations[0].participant_uid, "1234567890");
}

#[test]
fn test_03_combo_page_json_serialization_roundtrip() {
    let page = ComboConversationsPage {
        conversations: vec![DiscoveredConversation {
            conversation_id: "0:1:100:200".to_string(),
            participant_uid: "100".to_string(),
            last_message_timestamp: 1770000000,
            read_index: 5,
            max_index: 10,
            unread_count: 5,
        }],
        has_more: true,
        next_cursor: 1770000000,
        tag9_count: 1,
        tag2_count: 0,
    };

    let json_val = serde_json::to_value(&page).expect("serialize page");
    assert_eq!(json_val["has_more"], true);
    assert_eq!(json_val["next_cursor"], 1770000000);
    assert_eq!(json_val["conversations"].as_array().unwrap().len(), 1);

    let decoded: ComboConversationsPage =
        serde_json::from_value(json_val).expect("deserialize page");
    assert_eq!(decoded, page);
}
