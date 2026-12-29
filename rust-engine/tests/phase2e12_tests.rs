use daily_streak_engine::conversation::ConversationClient;
use daily_streak_engine::im_envelope::ImEnvelope;
use daily_streak_engine::message::{SendMessageRequest, VideoCardPayload};
use daily_streak_engine::session::Session;
use daily_streak_engine::websocket::{build_video_card_frame, VideoCardSendParams};
use std::collections::HashMap;

fn make_test_session() -> Session {
    let mut cookies = HashMap::new();
    cookies.insert("sessionid".to_string(), "valid_sessionid".to_string());
    cookies.insert("ttwid".to_string(), "valid_ttwid".to_string());
    Session::new(cookies, None)
}

/// Test 1: Recipient UID smaller than sender UID
#[test]
fn test_recipient_uid_smaller_than_sender_uid() {
    let sender_uid = "7560756121511429140";
    let recipient_uid = "7243283608315560966";

    let cid = ConversationClient::build_conversation_id(recipient_uid, sender_uid);
    assert_eq!(
        cid, "0:1:7243283608315560966:7560756121511429140",
        "Smaller recipient UID must be placed first"
    );
}

/// Test 2: Recipient UID greater than sender UID (Vinh case)
#[test]
fn test_recipient_uid_greater_than_sender_uid() {
    let sender_uid = "7560756121511429140";
    let recipient_uid = "7600401328255124481";

    let cid = ConversationClient::build_conversation_id(recipient_uid, sender_uid);
    assert_eq!(
        cid, "0:1:7560756121511429140:7600401328255124481",
        "Smaller sender UID must be placed first when recipient UID is larger"
    );
}

/// Test 3: Argument-order independence
#[test]
fn test_argument_order_independence() {
    let uid1 = "7560756121511429140";
    let uid2 = "7600401328255124481";

    let cid_forward = ConversationClient::build_conversation_id(uid1, uid2);
    let cid_reverse = ConversationClient::build_conversation_id(uid2, uid1);

    assert_eq!(cid_forward, cid_reverse);
    assert_eq!(cid_forward, "0:1:7560756121511429140:7600401328255124481");

    // Test with whitespace
    let cid_ws = ConversationClient::build_conversation_id(
        "  7560756121511429140 \n",
        " 7600401328255124481 ",
    );
    assert_eq!(cid_ws, "0:1:7560756121511429140:7600401328255124481");

    // Test with smaller recipient
    let uid3 = "6790873866824434689";
    let cid_small_forward = ConversationClient::build_conversation_id(uid1, uid3);
    let cid_small_reverse = ConversationClient::build_conversation_id(uid3, uid1);
    assert_eq!(cid_small_forward, cid_small_reverse);
    assert_eq!(
        cid_small_forward,
        "0:1:6790873866824434689:7560756121511429140"
    );
}

/// Test 4: Actual Video Card wire frame verification for both recipient UID cases
#[test]
fn test_actual_video_card_wire_frame_matches_canonical_cid() {
    let session = make_test_session();
    let sender_uid = "7560756121511429140";

    // 4A: Vinh case (recipient > sender)
    let vinh_recipient_uid = "7600401328255124481";
    let params_vinh = VideoCardSendParams {
        recipient_uid: vinh_recipient_uid,
        sender_uid,
        conversation_short_id: 0,
        item_id: "7692788440974298375",
        author_uid: "7680477208565941269",
        author_sec_uid: "MS4wLjABAAAA",
        author_name: "Author",
        thumb_url: "https://example.com/thumb.jpg",
        cover_url: "https://example.com/cover.jpg",
        cover_width: None,
        cover_height: None,
    };

    let frame_vinh = build_video_card_frame(
        &params_vinh,
        &session,
        "7656371827538658836",
        1,
        "uuid-vinh-12345",
    )
    .unwrap();
    let im_env_vinh = ImEnvelope::decode(&frame_vinh.payload).unwrap();
    let s609_vinh = SendMessageRequest::decode_from_envelope_payload(&im_env_vinh.payload).unwrap();

    // Verify canonical conversation ID on the wire
    assert_eq!(
        s609_vinh.conversation_id, "0:1:7560756121511429140:7600401328255124481",
        "Wire frame conversation ID must match canonical min:max ordering for Vinh"
    );
    assert_eq!(s609_vinh.message_type, 8, "Message type must remain 8");
    assert_eq!(
        s609_vinh.client_message_id, "uuid-vinh-12345",
        "Client message UUID must be correctly encoded"
    );

    let card_vinh = VideoCardPayload::from_json(&s609_vinh.content).unwrap();
    assert_eq!(card_vinh.awe_type, 800, "aweType must remain 800");
    assert_eq!(
        card_vinh.item_id, "7692788440974298375",
        "Item ID must remain unchanged"
    );

    // 4B: Successful recipient case (recipient < sender)
    let huylong_recipient_uid = "6790873866824434689";
    let params_huylong = VideoCardSendParams {
        recipient_uid: huylong_recipient_uid,
        sender_uid,
        conversation_short_id: 0,
        item_id: "7657120027820264711",
        author_uid: "7680477208565941269",
        author_sec_uid: "MS4wLjABAAAA",
        author_name: "Author",
        thumb_url: "https://example.com/thumb.jpg",
        cover_url: "https://example.com/cover.jpg",
        cover_width: None,
        cover_height: None,
    };

    let frame_huylong = build_video_card_frame(
        &params_huylong,
        &session,
        "7656371827538658836",
        2,
        "uuid-huylong-67890",
    )
    .unwrap();
    let im_env_huylong = ImEnvelope::decode(&frame_huylong.payload).unwrap();
    let s609_huylong =
        SendMessageRequest::decode_from_envelope_payload(&im_env_huylong.payload).unwrap();

    assert_eq!(
        s609_huylong.conversation_id, "0:1:6790873866824434689:7560756121511429140",
        "Wire frame conversation ID must match canonical min:max ordering for existing recipients"
    );
    assert_eq!(s609_huylong.message_type, 8);
    assert_eq!(s609_huylong.client_message_id, "uuid-huylong-67890");

    let card_huylong = VideoCardPayload::from_json(&s609_huylong.content).unwrap();
    assert_eq!(card_huylong.awe_type, 800);
    assert_eq!(card_huylong.item_id, "7657120027820264711");
}

/// Test 5: Other conversation call sites audit
#[test]
fn test_delivery_engine_conversation_id_matches_websocket_wire_frame() {
    let current_uid = "7560756121511429140";
    let recipient_uid = "7600401328255124481";

    let delivery_engine_cid = ConversationClient::build_conversation_id(current_uid, recipient_uid);

    let session = make_test_session();
    let params = VideoCardSendParams {
        recipient_uid,
        sender_uid: current_uid,
        conversation_short_id: 0,
        item_id: "7692788440974298375",
        author_uid: "7680477208565941269",
        author_sec_uid: "MS4wLjABAAAA",
        author_name: "Author",
        thumb_url: "https://example.com/thumb.jpg",
        cover_url: "https://example.com/cover.jpg",
        cover_width: None,
        cover_height: None,
    };

    let frame = build_video_card_frame(&params, &session, "12345", 1, "test-id").unwrap();
    let im_env = ImEnvelope::decode(&frame.payload).unwrap();
    let s609 = SendMessageRequest::decode_from_envelope_payload(&im_env.payload).unwrap();

    assert_eq!(
        delivery_engine_cid, s609.conversation_id,
        "DeliveryEngine conversation ID must perfectly equal WebSocket wire frame conversation ID"
    );
}
