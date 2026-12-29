use crate::types::{EngineError, ImMessage, StreakInfo};
use serde::{Deserialize, Serialize};

pub const WIRE_VARINT: u8 = 0;
pub const WIRE_64BIT: u8 = 1;
pub const WIRE_LENGTH_DELIMITED: u8 = 2;
pub const WIRE_START_GROUP: u8 = 3;
pub const WIRE_END_GROUP: u8 = 4;
pub const WIRE_32BIT: u8 = 5;

pub const MAX_GROUP_DEPTH: usize = 16;

pub fn encode_varint(mut val: u64, buf: &mut Vec<u8>) {
    loop {
        let mut byte = (val & 0x7F) as u8;
        val >>= 7;
        if val != 0 {
            byte |= 0x80;
            buf.push(byte);
        } else {
            buf.push(byte);
            break;
        }
    }
}

pub fn encode_tag(field_number: u32, wire_type: u8, buf: &mut Vec<u8>) {
    let key = ((field_number as u64) << 3) | (wire_type as u64 & 0x07);
    encode_varint(key, buf);
}

pub fn encode_varint_field(field_number: u32, val: u64, buf: &mut Vec<u8>) {
    encode_tag(field_number, WIRE_VARINT, buf);
    encode_varint(val, buf);
}

pub fn encode_length_delimited_field(field_number: u32, data: &[u8], buf: &mut Vec<u8>) {
    encode_tag(field_number, WIRE_LENGTH_DELIMITED, buf);
    encode_varint(data.len() as u64, buf);
    buf.extend_from_slice(data);
}

pub fn encode_string_field(field_number: u32, s: &str, buf: &mut Vec<u8>) {
    encode_length_delimited_field(field_number, s.as_bytes(), buf);
}

pub fn decode_varint(buf: &[u8], offset: &mut usize) -> Result<u64, EngineError> {
    let mut result = 0u64;
    let mut shift = 0;
    while *offset < buf.len() {
        let byte = buf[*offset];
        *offset += 1;
        result |= ((byte & 0x7F) as u64) << shift;
        if (byte & 0x80) == 0 {
            return Ok(result);
        }
        shift += 7;
        if shift >= 64 {
            return Err(EngineError::ProtobufError("Varint overflow".to_string()));
        }
    }
    Err(EngineError::ProtobufError(
        "Unexpected EOF while decoding varint".to_string(),
    ))
}

pub fn decode_tag(buf: &[u8], offset: &mut usize) -> Result<Option<(u32, u8)>, EngineError> {
    if *offset >= buf.len() {
        return Ok(None);
    }
    let tag = decode_varint(buf, offset)?;
    let wire_type = (tag & 0x07) as u8;
    let field_number = (tag >> 3) as u32;
    if field_number == 0 {
        return Err(EngineError::ProtobufError(
            "Invalid field number 0 in tag".to_string(),
        ));
    }
    Ok(Some((field_number, wire_type)))
}

pub fn decode_length_delimited<'a>(
    buf: &'a [u8],
    offset: &mut usize,
) -> Result<&'a [u8], EngineError> {
    let len = decode_varint(buf, offset)? as usize;
    if *offset + len > buf.len() {
        return Err(EngineError::ProtobufError(format!(
            "Length-delimited field exceeds buffer: need {} bytes at offset {}, total {}",
            len,
            *offset,
            buf.len()
        )));
    }
    let slice = &buf[*offset..*offset + len];
    *offset += len;
    Ok(slice)
}

pub fn decode_string(buf: &[u8], offset: &mut usize) -> Result<String, EngineError> {
    let slice = decode_length_delimited(buf, offset)?;
    String::from_utf8(slice.to_vec())
        .map_err(|e| EngineError::ProtobufError(format!("Invalid UTF-8 string: {e}")))
}

pub fn skip_field(wire_type: u8, buf: &[u8], offset: &mut usize) -> Result<(), EngineError> {
    skip_field_internal(None, wire_type, buf, offset, 0)
}

pub fn skip_field_with_tag(
    field_num: u32,
    wire_type: u8,
    buf: &[u8],
    offset: &mut usize,
) -> Result<(), EngineError> {
    skip_field_internal(Some(field_num), wire_type, buf, offset, 0)
}

fn skip_group(
    group_field_num: u32,
    buf: &[u8],
    offset: &mut usize,
    depth: usize,
) -> Result<(), EngineError> {
    if depth > MAX_GROUP_DEPTH {
        return Err(EngineError::ProtobufError(format!(
            "Group nesting depth limit of {MAX_GROUP_DEPTH} exceeded"
        )));
    }

    loop {
        if *offset >= buf.len() {
            return Err(EngineError::ProtobufError(format!(
                "Unexpected EOF while skipping group field {group_field_num}"
            )));
        }

        let (tag_field_num, wire_type) = match decode_tag(buf, offset)? {
            Some(pair) => pair,
            None => {
                return Err(EngineError::ProtobufError(format!(
                    "Unexpected EOF while skipping group field {group_field_num}"
                )));
            }
        };

        if tag_field_num == 0 {
            return Err(EngineError::ProtobufError(
                "Invalid field number 0 encountered inside group".to_string(),
            ));
        }

        match wire_type {
            WIRE_END_GROUP => {
                if tag_field_num == group_field_num {
                    return Ok(());
                } else {
                    return Err(EngineError::ProtobufError(format!(
                        "Mismatched end group tag: expected field {group_field_num}, found {tag_field_num}"
                    )));
                }
            }
            WIRE_START_GROUP => {
                skip_group(tag_field_num, buf, offset, depth + 1)?;
            }
            _ => {
                skip_field_internal(Some(tag_field_num), wire_type, buf, offset, depth)?;
            }
        }
    }
}

fn skip_field_internal(
    field_num: Option<u32>,
    wire_type: u8,
    buf: &[u8],
    offset: &mut usize,
    depth: usize,
) -> Result<(), EngineError> {
    match wire_type {
        WIRE_VARINT => {
            decode_varint(buf, offset)?;
        }
        WIRE_64BIT => {
            if *offset + 8 > buf.len() {
                return Err(EngineError::ProtobufError(
                    "EOF while skipping 64-bit field".to_string(),
                ));
            }
            *offset += 8;
        }
        WIRE_LENGTH_DELIMITED => {
            let len = decode_varint(buf, offset)? as usize;
            if *offset + len > buf.len() {
                return Err(EngineError::ProtobufError(
                    "EOF while skipping length-delimited field".to_string(),
                ));
            }
            *offset += len;
        }
        WIRE_START_GROUP => {
            let fn_num = field_num.ok_or_else(|| {
                EngineError::ProtobufError(
                    "Cannot skip start group without field number".to_string(),
                )
            })?;
            skip_group(fn_num, buf, offset, depth + 1)?;
        }
        WIRE_END_GROUP => {
            return Err(EngineError::ProtobufError(
                "Encountered unexpected end group tag outside of group".to_string(),
            ));
        }
        WIRE_32BIT => {
            if *offset + 4 > buf.len() {
                return Err(EngineError::ProtobufError(
                    "EOF while skipping 32-bit field".to_string(),
                ));
            }
            *offset += 4;
        }
        _ => {
            return Err(EngineError::ProtobufError(format!(
                "Unknown wire type: {wire_type}"
            )));
        }
    }
    Ok(())
}

/// Decodes the Protobuf response from `/tiktok/v1/im/streaks/get`
pub fn decode_streaks_response(buf: &[u8]) -> Result<Vec<StreakInfo>, EngineError> {
    let mut streaks = Vec::new();
    let mut offset = 0;

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (2, WIRE_LENGTH_DELIMITED) => {
                let item_bytes = decode_length_delimited(buf, &mut offset)?;
                if let Ok(streak) = decode_single_streak(item_bytes) {
                    streaks.push(streak);
                }
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    Ok(streaks)
}

fn decode_single_streak(buf: &[u8]) -> Result<StreakInfo, EngineError> {
    let mut offset = 0;
    let mut conversation_id = String::new();
    let mut streak_count = 0u32;
    let mut is_active = false;
    let mut expire_timestamp_ms = 0u64;
    let mut update_timestamp_ms = 0u64;

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (1, WIRE_LENGTH_DELIMITED) => {
                conversation_id = decode_string(buf, &mut offset)?;
            }
            (2, WIRE_VARINT) => {
                streak_count = decode_varint(buf, &mut offset)? as u32;
            }
            (3, WIRE_VARINT) => {
                expire_timestamp_ms = decode_varint(buf, &mut offset)?;
                // If timestamp is in seconds, convert to milliseconds
                if expire_timestamp_ms < 100_000_000_000 {
                    expire_timestamp_ms *= 1000;
                }
            }
            (4, WIRE_VARINT) => {
                update_timestamp_ms = decode_varint(buf, &mut offset)?;
                if update_timestamp_ms < 100_000_000_000 {
                    update_timestamp_ms *= 1000;
                }
            }
            (5, WIRE_VARINT) => {
                is_active = decode_varint(buf, &mut offset)? != 0;
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    Ok(StreakInfo {
        conversation_id,
        streak_count,
        is_active,
        expire_timestamp_ms,
        update_timestamp_ms,
    })
}

/// Decodes the Protobuf response from `/v1/message/get_by_conversation` or `/v1/message/get_by_user_combo`.
/// Safely handles:
/// 1. Outer IMResponseEnvelope (Tag 3: status_code, Tag 4: status_msg, Tag 6 / 8: inner payload)
/// 2. Direct message responses (Tag 2: repeated ImMessage)
/// 3. Legacy group wire types (wire type 3/4)
pub fn decode_get_by_conversation_response(buf: &[u8]) -> Result<Vec<ImMessage>, EngineError> {
    if buf.is_empty() {
        return Ok(Vec::new());
    }

    // 1. Check for JSON error or payload (TikTok API gateway often returns JSON for RPC errors)
    if let Ok(s) = std::str::from_utf8(buf) {
        let trimmed = s.trim();
        if trimmed.starts_with('{') {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(trimmed) {
                let status_code = v
                    .get("status_code")
                    .and_then(|x| x.as_i64())
                    .map(|x| x as u32);
                let error_desc = v
                    .get("error_desc")
                    .or_else(|| v.get("status_msg"))
                    .or_else(|| v.get("message"))
                    .and_then(|x| x.as_str());

                if let Some(code) = status_code {
                    if code != 0 {
                        let msg = error_desc.unwrap_or("unknown error");
                        return Err(EngineError::Internal(format!(
                            "TikTok IM API error: {code}: {msg}"
                        )));
                    }
                }

                let messages_arr = v.get("messages").and_then(|m| m.as_array()).or_else(|| {
                    v.get("body")
                        .and_then(|b| b.get("messages_per_user_combo_body"))
                        .and_then(|c| c.get("inboxes"))
                        .and_then(|inb| inb.as_array())
                        .and_then(|arr| arr.first())
                        .and_then(|i0| i0.get("messages"))
                        .and_then(|m| m.as_array())
                });

                if let Some(messages_arr) = messages_arr {
                    let mut msgs = Vec::new();
                    for item in messages_arr {
                        let conv_id = item
                            .get("conversation_id")
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_string();
                        let s_id = item
                            .get("server_message_id")
                            .and_then(|x| x.as_u64())
                            .unwrap_or(0);
                        let raw_time = item
                            .get("create_time_us")
                            .or_else(|| item.get("create_time_ms"))
                            .or_else(|| item.get("create_time"))
                            .and_then(|x| x.as_u64())
                            .unwrap_or(0);
                        let (c_time_us, c_time_ms) = if raw_time >= 100_000_000_000_000 {
                            (raw_time, raw_time / 1000)
                        } else {
                            (raw_time * 1000, raw_time)
                        };
                        let m_type = item
                            .get("message_type")
                            .and_then(|x| x.as_u64())
                            .unwrap_or(0) as u32;
                        let sender = item.get("sender").and_then(|x| x.as_u64()).unwrap_or(0);
                        let content = item
                            .get("content")
                            .and_then(|x| x.as_str())
                            .unwrap_or("")
                            .to_string();
                        let client_mid = item
                            .get("client_message_id")
                            .and_then(|x| x.as_str())
                            .or_else(|| {
                                item.get("ext")
                                    .and_then(|e| e.get("s:client_message_id"))
                                    .and_then(|x| x.as_str())
                            })
                            .map(|x| x.to_string());
                        msgs.push(ImMessage {
                            conversation_id: conv_id,
                            server_message_id: s_id,
                            create_time_us: c_time_us,
                            create_time_ms: c_time_ms,
                            message_type: m_type,
                            sender_uid: sender,
                            content,
                            client_message_id: client_mid,
                        });
                    }
                    return Ok(msgs);
                }

                if let Some(code) = status_code {
                    if code == 0 {
                        return Ok(Vec::new());
                    }
                }
            }
        }
    }

    let mut offset = 0;
    let mut outer_status_code: Option<u32> = None;
    let mut outer_status_msg: Option<String> = None;
    let mut inner_payload: Option<&[u8]> = None;
    let mut direct_messages = Vec::new();

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (1, WIRE_VARINT) => {
                let _cmd = decode_varint(buf, &mut offset)?;
            }
            (2, WIRE_VARINT) => {
                let _seq = decode_varint(buf, &mut offset)?;
            }
            (2, WIRE_LENGTH_DELIMITED) => {
                let msg_bytes = decode_length_delimited(buf, &mut offset)?;
                let msg = decode_single_im_message(msg_bytes)?;
                direct_messages.push(msg);
            }
            (3, WIRE_VARINT) => {
                outer_status_code = Some(decode_varint(buf, &mut offset)? as u32);
            }
            (4, WIRE_LENGTH_DELIMITED) => {
                outer_status_msg = Some(decode_string(buf, &mut offset)?);
            }
            (6, WIRE_LENGTH_DELIMITED) => {
                inner_payload = Some(decode_length_delimited(buf, &mut offset)?);
            }
            (8, WIRE_LENGTH_DELIMITED) => {
                if inner_payload.is_none() {
                    inner_payload = Some(decode_length_delimited(buf, &mut offset)?);
                } else {
                    skip_field_with_tag(field_num, wire_type, buf, &mut offset)?;
                }
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    // Check envelope status code: if non-zero, fail with server error message
    if let Some(code) = outer_status_code {
        if code != 0 {
            let msg = outer_status_msg.unwrap_or_else(|| format!("status_code {code}"));
            return Err(EngineError::Internal(format!(
                "TikTok IM API error: {code}: {msg}"
            )));
        }
    }

    // If an inner payload is present, extract messages from it
    if let Some(payload) = inner_payload {
        let mut inner_messages = Vec::new();
        decode_messages_from_body(payload, &mut inner_messages)?;
        if !inner_messages.is_empty() {
            return Ok(inner_messages);
        }
    }

    // Direct / synthetic messages
    if !direct_messages.is_empty() {
        return Ok(direct_messages);
    }

    Ok(Vec::new())
}

fn decode_messages_from_body(buf: &[u8], messages: &mut Vec<ImMessage>) -> Result<(), EngineError> {
    let mut offset = 0;
    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (1, WIRE_LENGTH_DELIMITED) => {
                let item_bytes = decode_length_delimited(buf, &mut offset)?;
                let mut sub_messages = Vec::new();
                let _ = decode_messages_from_body(item_bytes, &mut sub_messages);
                if !sub_messages.is_empty() {
                    messages.extend(sub_messages);
                } else if let Ok(msg) = decode_single_im_message(item_bytes) {
                    if !msg.conversation_id.is_empty() || msg.server_message_id > 0 {
                        messages.push(msg);
                    }
                }
            }
            (2, WIRE_LENGTH_DELIMITED) => {
                let item_bytes = decode_length_delimited(buf, &mut offset)?;
                if let Ok(msg) = decode_single_im_message(item_bytes) {
                    if !msg.conversation_id.is_empty() || msg.server_message_id > 0 {
                        messages.push(msg);
                    }
                }
            }
            (fn_num, WIRE_LENGTH_DELIMITED) if fn_num >= 100 => {
                let nested = decode_length_delimited(buf, &mut offset)?;
                let _ = decode_messages_from_body(nested, messages);
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }
    Ok(())
}

pub fn extract_peer_uid_from_cid(conversation_id: &str, current_user_uid: Option<u64>) -> String {
    if conversation_id.starts_with("0:1:") {
        let parts: Vec<&str> = conversation_id.split(':').collect();
        if parts.len() >= 4 {
            let u1 = parts[2];
            let u2 = parts[3];
            if let Some(cuid) = current_user_uid {
                let cuid_str = cuid.to_string();
                if u1 == cuid_str {
                    return u2.to_string();
                } else {
                    return u1.to_string();
                }
            } else {
                return u1.to_string();
            }
        }
    }
    String::new()
}

#[derive(Debug, Clone, Default, Serialize, Deserialize, PartialEq, Eq)]
pub struct ComboConversationsPage {
    pub conversations: Vec<crate::types::DiscoveredConversation>,
    pub has_more: bool,
    pub next_cursor: u64,
    #[serde(default)]
    pub tag9_count: usize,
    #[serde(default)]
    pub tag2_count: usize,
}

pub fn decode_combo_conversations(
    buf: &[u8],
    current_user_uid: Option<u64>,
) -> Result<Vec<crate::types::DiscoveredConversation>, EngineError> {
    decode_combo_conversations_page(buf, current_user_uid).map(|p| p.conversations)
}

pub fn decode_combo_conversations_page(
    buf: &[u8],
    current_user_uid: Option<u64>,
) -> Result<ComboConversationsPage, EngineError> {
    if buf.is_empty() {
        return Ok(ComboConversationsPage::default());
    }

    if let Ok(s) = std::str::from_utf8(buf) {
        let trimmed = s.trim();
        if trimmed.starts_with('{') {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(trimmed) {
                let status_code = v
                    .get("status_code")
                    .and_then(|x| x.as_i64())
                    .map(|x| x as u32);
                let error_desc = v
                    .get("error_desc")
                    .or_else(|| v.get("status_msg"))
                    .or_else(|| v.get("message"))
                    .and_then(|x| x.as_str());

                if let Some(code) = status_code {
                    if code != 0 {
                        let msg = error_desc.unwrap_or("unknown error");
                        return Err(EngineError::Internal(format!(
                            "TikTok IM API error: {code}: {msg}"
                        )));
                    }
                }

                let mut convs = Vec::new();
                let my_uid = current_user_uid.or_else(|| {
                    v.get("user_id")
                        .or_else(|| v.get("uid"))
                        .and_then(|x| x.as_u64())
                });

                let inboxes_arr = v
                    .get("body")
                    .and_then(|b| b.get("messages_per_user_combo_body"))
                    .and_then(|c| c.get("inboxes"))
                    .and_then(|inb| inb.as_array());

                let mut has_more = false;
                let mut next_cursor = 0u64;

                if let Some(first_inbox) = inboxes_arr.and_then(|arr| arr.first()) {
                    has_more = first_inbox
                        .get("has_more")
                        .and_then(|x| x.as_bool().or_else(|| x.as_i64().map(|n| n != 0)))
                        .unwrap_or(false);
                    next_cursor = first_inbox
                        .get("next_cursor")
                        .or_else(|| first_inbox.get("cursor"))
                        .and_then(|x| x.as_u64())
                        .unwrap_or(0);

                    if let Some(conv_arr) =
                        first_inbox.get("conversations").and_then(|c| c.as_array())
                    {
                        for item in conv_arr {
                            let cid = item
                                .get("conversation_id")
                                .and_then(|x| x.as_str())
                                .unwrap_or("")
                                .to_string();
                            let p_uid = item
                                .get("participant_uid")
                                .and_then(|x| x.as_str())
                                .map(|s| s.to_string())
                                .unwrap_or_else(|| extract_peer_uid_from_cid(&cid, my_uid));
                            let read_idx =
                                item.get("read_index").and_then(|x| x.as_u64()).unwrap_or(0);
                            let max_idx = item
                                .get("max_index")
                                .and_then(|x| x.as_u64())
                                .unwrap_or(read_idx);
                            let last_ts = item
                                .get("last_message_timestamp")
                                .and_then(|x| x.as_u64())
                                .unwrap_or(0);
                            if !cid.is_empty() && !p_uid.is_empty() {
                                convs.push(crate::types::DiscoveredConversation {
                                    conversation_id: cid,
                                    participant_uid: p_uid,
                                    last_message_timestamp: last_ts,
                                    read_index: read_idx,
                                    max_index: max_idx,
                                    unread_count: max_idx.saturating_sub(read_idx),
                                });
                            }
                        }
                    }

                    if convs.is_empty() {
                        if let Some(msg_arr) =
                            first_inbox.get("messages").and_then(|m| m.as_array())
                        {
                            let mut seen_cids = std::collections::HashSet::new();
                            for item in msg_arr {
                                let cid = item
                                    .get("conversation_id")
                                    .and_then(|x| x.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                if !cid.is_empty() && !seen_cids.contains(&cid) {
                                    seen_cids.insert(cid.clone());
                                    let p_uid = extract_peer_uid_from_cid(&cid, my_uid);
                                    let last_ts = item
                                        .get("create_time")
                                        .and_then(|x| x.as_u64())
                                        .unwrap_or(0);
                                    if !p_uid.is_empty() {
                                        convs.push(crate::types::DiscoveredConversation {
                                            conversation_id: cid,
                                            participant_uid: p_uid,
                                            last_message_timestamp: last_ts,
                                            read_index: 0,
                                            max_index: 0,
                                            unread_count: 0,
                                        });
                                    }
                                }
                            }
                        }
                    }
                }

                return Ok(ComboConversationsPage {
                    conversations: convs,
                    has_more,
                    next_cursor,
                    tag9_count: 0,
                    tag2_count: 0,
                });
            }
        }
    }

    let mut offset = 0;
    let mut inner_payload: Option<&[u8]> = None;
    let mut resolved_current_uid = current_user_uid;

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (6, WIRE_LENGTH_DELIMITED) => {
                inner_payload = Some(decode_length_delimited(buf, &mut offset)?);
            }
            (8, WIRE_LENGTH_DELIMITED) => {
                if inner_payload.is_none() {
                    inner_payload = Some(decode_length_delimited(buf, &mut offset)?);
                } else {
                    skip_field_with_tag(field_num, wire_type, buf, &mut offset)?;
                }
            }
            (15, WIRE_VARINT) => {
                let uid = decode_varint(buf, &mut offset)?;
                if resolved_current_uid.is_none() && uid > 0 {
                    resolved_current_uid = Some(uid);
                }
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    let Some(payload) = inner_payload else {
        return Ok(ComboConversationsPage::default());
    };

    let mut convs = Vec::new();
    let mut has_more = false;
    let mut next_cursor = 0u64;
    let mut tag9_count = 0usize;
    let mut tag2_count = 0usize;

    decode_conversations_from_body(
        payload,
        resolved_current_uid,
        &mut convs,
        &mut has_more,
        &mut next_cursor,
        &mut tag9_count,
        &mut tag2_count,
    )?;

    Ok(ComboConversationsPage {
        conversations: convs,
        has_more,
        next_cursor,
        tag9_count,
        tag2_count,
    })
}

fn decode_inbox_body(
    buf: &[u8],
    current_user_uid: Option<u64>,
    convs: &mut Vec<crate::types::DiscoveredConversation>,
    has_more: &mut bool,
    next_cursor: &mut u64,
    tag9_count: &mut usize,
    tag2_count: &mut usize,
) -> Result<(), EngineError> {
    let mut offset = 0;
    let mut page_convs = Vec::new();
    let mut fallback_msg_convs = Vec::new();

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (4, WIRE_VARINT) => {
                let val = decode_varint(buf, &mut offset)?;
                *has_more = val != 0;
            }
            (5, WIRE_VARINT) => {
                let val = decode_varint(buf, &mut offset)?;
                if val > 0 {
                    *next_cursor = val;
                }
            }
            (9, WIRE_LENGTH_DELIMITED) => {
                let item_bytes = decode_length_delimited(buf, &mut offset)?;
                if let Ok(conv) = decode_single_conversation(item_bytes, current_user_uid) {
                    if !conv.conversation_id.is_empty() && !conv.participant_uid.is_empty() {
                        page_convs.push(conv);
                    }
                }
            }
            (2, WIRE_LENGTH_DELIMITED) => {
                let item_bytes = decode_length_delimited(buf, &mut offset)?;
                if let Ok(msg) = decode_single_im_message(item_bytes) {
                    if !msg.conversation_id.is_empty() {
                        let p_uid =
                            extract_peer_uid_from_cid(&msg.conversation_id, current_user_uid);
                        if !p_uid.is_empty() {
                            fallback_msg_convs.push(crate::types::DiscoveredConversation {
                                conversation_id: msg.conversation_id,
                                participant_uid: p_uid,
                                last_message_timestamp: msg.create_time_us,
                                read_index: 0,
                                max_index: 0,
                                unread_count: 0,
                            });
                        }
                    }
                }
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    *tag9_count += page_convs.len();
    *tag2_count += fallback_msg_convs.len();

    if !page_convs.is_empty() {
        convs.extend(page_convs);
    } else if !fallback_msg_convs.is_empty() {
        let mut seen = std::collections::HashSet::new();
        for c in fallback_msg_convs {
            if seen.insert(c.conversation_id.clone()) {
                convs.push(c);
            }
        }
    }

    Ok(())
}

fn decode_conversations_from_body(
    buf: &[u8],
    current_user_uid: Option<u64>,
    convs: &mut Vec<crate::types::DiscoveredConversation>,
    has_more: &mut bool,
    next_cursor: &mut u64,
    tag9_count: &mut usize,
    tag2_count: &mut usize,
) -> Result<(), EngineError> {
    let mut offset = 0;
    let mut has_nested_inbox = false;

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (1, WIRE_LENGTH_DELIMITED) => {
                has_nested_inbox = true;
                let item_bytes = decode_length_delimited(buf, &mut offset)?;
                decode_inbox_body(
                    item_bytes,
                    current_user_uid,
                    convs,
                    has_more,
                    next_cursor,
                    tag9_count,
                    tag2_count,
                )?;
            }
            (fn_num, WIRE_LENGTH_DELIMITED) if fn_num >= 100 => {
                has_nested_inbox = true;
                let nested = decode_length_delimited(buf, &mut offset)?;
                let _ = decode_conversations_from_body(
                    nested,
                    current_user_uid,
                    convs,
                    has_more,
                    next_cursor,
                    tag9_count,
                    tag2_count,
                );
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    if !has_nested_inbox {
        decode_inbox_body(
            buf,
            current_user_uid,
            convs,
            has_more,
            next_cursor,
            tag9_count,
            tag2_count,
        )?;
    }

    Ok(())
}

fn decode_single_conversation(
    buf: &[u8],
    current_user_uid: Option<u64>,
) -> Result<crate::types::DiscoveredConversation, EngineError> {
    let mut offset = 0;
    let mut conversation_id = String::new();
    let mut read_index = 0u64;
    let mut max_index = 0u64;
    let mut last_message_timestamp = 0u64;

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (4, WIRE_LENGTH_DELIMITED) => {
                conversation_id = decode_string(buf, &mut offset)?;
            }
            (5, WIRE_VARINT) => {
                read_index = decode_varint(buf, &mut offset)?;
            }
            (6, WIRE_VARINT) => {
                max_index = decode_varint(buf, &mut offset)?;
            }
            (7, WIRE_VARINT) => {
                last_message_timestamp = decode_varint(buf, &mut offset)?;
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    let participant_uid = extract_peer_uid_from_cid(&conversation_id, current_user_uid);

    let unread_count = max_index.saturating_sub(read_index);

    Ok(crate::types::DiscoveredConversation {
        conversation_id,
        participant_uid,
        last_message_timestamp,
        read_index,
        max_index,
        unread_count,
    })
}

fn decode_single_im_message(buf: &[u8]) -> Result<ImMessage, EngineError> {
    let mut offset = 0;
    let mut conversation_id = String::new();
    let mut server_message_id = 0u64;
    let mut create_time_us = 0u64;
    let mut create_time_ms = 0u64;
    let mut message_type = 0u32;
    let mut sender_uid = 0u64;
    let mut content = String::new();
    let mut client_message_id = None;

    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (1, WIRE_LENGTH_DELIMITED) => {
                conversation_id = decode_string(buf, &mut offset)?;
            }
            (3, WIRE_VARINT) => {
                server_message_id = decode_varint(buf, &mut offset)?;
            }
            (4, WIRE_VARINT) => {
                let wire_ts = decode_varint(buf, &mut offset)?;
                if wire_ts >= 100_000_000_000_000 {
                    create_time_us = wire_ts;
                    create_time_ms = wire_ts / 1_000;
                } else {
                    create_time_us = wire_ts * 1_000;
                    create_time_ms = wire_ts;
                }
            }
            (6, WIRE_VARINT) => {
                message_type = decode_varint(buf, &mut offset)? as u32;
            }
            (7, WIRE_VARINT) => {
                sender_uid = decode_varint(buf, &mut offset)?;
            }
            (8, WIRE_LENGTH_DELIMITED) => {
                content = decode_string(buf, &mut offset)?;
            }
            (9, WIRE_LENGTH_DELIMITED) => {
                let ext_bytes = decode_length_delimited(buf, &mut offset)?;
                if client_message_id.is_none() {
                    client_message_id = extract_client_message_id(ext_bytes);
                }
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    Ok(ImMessage {
        conversation_id,
        server_message_id,
        create_time_us,
        create_time_ms,
        message_type,
        sender_uid,
        content,
        client_message_id,
    })
}

fn extract_client_message_id(ext_bytes: &[u8]) -> Option<String> {
    // 1. Try decoding as Protobuf Map entries (repeated key-value: Tag 1 string, Tag 2 string)
    let mut offset = 0;
    while let Ok(Some((field_num, wire_type))) = decode_tag(ext_bytes, &mut offset) {
        if wire_type == WIRE_LENGTH_DELIMITED {
            if let Ok(entry_bytes) = decode_length_delimited(ext_bytes, &mut offset) {
                let mut e_offset = 0;
                let mut key = String::new();
                let mut val = String::new();
                while let Ok(Some((e_field, e_wt))) = decode_tag(entry_bytes, &mut e_offset) {
                    match (e_field, e_wt) {
                        (1, WIRE_LENGTH_DELIMITED) => {
                            if let Ok(s) = decode_string(entry_bytes, &mut e_offset) {
                                key = s;
                            }
                        }
                        (2, WIRE_LENGTH_DELIMITED) => {
                            if let Ok(s) = decode_string(entry_bytes, &mut e_offset) {
                                val = s;
                            }
                        }
                        (f, w) => {
                            let _ = skip_field_with_tag(f, w, entry_bytes, &mut e_offset);
                        }
                    }
                }
                if key == "s:client_message_id" && !val.is_empty() {
                    if let Ok(parsed) = uuid::Uuid::parse_str(val.trim()) {
                        return Some(parsed.to_string());
                    }
                    return Some(val);
                }
            }
        } else {
            let _ = skip_field_with_tag(field_num, wire_type, ext_bytes, &mut offset);
        }
    }

    // 2. Fallback: string pattern search in raw UTF-8 bytes
    if let Ok(ext_str) = std::str::from_utf8(ext_bytes) {
        if let Some(pos) = ext_str.find("s:client_message_id") {
            let remainder = &ext_str[pos + 19..];
            let clean = remainder
                .trim_start_matches(|c: char| c.is_ascii_punctuation() || c.is_whitespace());
            if clean.len() >= 36 {
                let candidate = &clean[..36];
                if uuid::Uuid::parse_str(candidate).is_ok() {
                    return Some(candidate.to_string());
                }
            }
        }
    }

    None
}

/// Encodes a `/v1/message/send` payload for a shared video card (message_type = 8)
pub fn encode_send_video_message_request(
    conversation_id: &str,
    client_message_id: &str,
    item_id: &str,
    author_name: &str,
    video_title: &str,
) -> Vec<u8> {
    let mut buf = Vec::new();

    // Field 1: conversation_id (string)
    encode_string_field(1, conversation_id, &mut buf);

    // Field 2: conversation_type (1 = one-on-one)
    encode_varint_field(2, 1, &mut buf);

    // Field 3: message_type (8 = share video card)
    encode_varint_field(3, 8, &mut buf);

    // Field 4: content (JSON string matching TikTok share video card schema)
    let content_json = serde_json::json!({
        "aweType": 800,
        "itemId": item_id,
        "authorName": author_name,
        "title": video_title,
        "source": "share_to_chat"
    })
    .to_string();
    encode_string_field(4, &content_json, &mut buf);

    // Field 5: client_message_id (string)
    encode_string_field(5, client_message_id, &mut buf);

    // Field 6: ext map attributes (source_aid: "1988", a:msg_req_type: "1")
    let mut ext_buf = Vec::new();
    encode_string_field(1, "s:client_message_id", &mut ext_buf);
    encode_string_field(2, client_message_id, &mut ext_buf);
    encode_length_delimited_field(6, &ext_buf, &mut buf);

    buf
}

/// Encodes a `/v1/message/get_by_conversation` request
pub fn encode_get_by_conversation_request(
    conversation_id: &str,
    cursor: u64,
    limit: u32,
) -> Vec<u8> {
    let mut buf = Vec::new();
    // Field 1: conversation_type = 1
    encode_varint_field(1, 1, &mut buf);
    // Field 2: conversation_id
    encode_string_field(2, conversation_id, &mut buf);
    // Field 3: cursor
    encode_varint_field(3, cursor, &mut buf);
    // Field 4: limit
    encode_varint_field(4, limit as u64, &mut buf);
    buf
}

/// Encodes a `/v1/message/get_by_user_combo` request wrapped in canonical `IMRequestEnvelope`
pub fn encode_get_by_user_combo_request(
    cursor: u64,
    limit: u32,
    device_id: &str,
    session: &crate::session::Session,
) -> Vec<u8> {
    // 1. Build MessagesPerUserComboRequestBody.inboxes (Field 1)
    let mut inboxes_buf = Vec::new();
    encode_varint_field(1, 0, &mut inboxes_buf); // inbox_type = 0
    encode_varint_field(2, cursor, &mut inboxes_buf); // cursor
    encode_varint_field(3, limit as u64, &mut inboxes_buf); // limit
    encode_varint_field(4, 8, &mut inboxes_buf); // sort/direction = 8

    // Wrap in Field 1 of cmd 204 body
    let mut combo_body = Vec::new();
    encode_length_delimited_field(1, &inboxes_buf, &mut combo_body);

    // Wrap in Field 204 of body
    let mut field8_payload = Vec::new();
    encode_length_delimited_field(204, &combo_body, &mut field8_payload);

    // 2. Build IMRequestEnvelope context metadata headers (Field 15)
    let mut im_headers = vec![
        crate::frontier::HeaderEntry::new("aid", "1988"),
        crate::frontier::HeaderEntry::new("app_name", "tiktok_web"),
        crate::frontier::HeaderEntry::new("channel", "web"),
        crate::frontier::HeaderEntry::new("device_platform", "web_pc"),
        crate::frontier::HeaderEntry::new("device_id", device_id),
        crate::frontier::HeaderEntry::new("region", "VN"),
        crate::frontier::HeaderEntry::new("priority_region", "VN"),
        crate::frontier::HeaderEntry::new("os", "linux"),
        crate::frontier::HeaderEntry::new("referer", "https://www.tiktok.com/"),
        crate::frontier::HeaderEntry::new("cookie_enabled", "true"),
        crate::frontier::HeaderEntry::new("screen_width", "1280"),
        crate::frontier::HeaderEntry::new("screen_height", "720"),
        crate::frontier::HeaderEntry::new("browser_language", "en-US"),
        crate::frontier::HeaderEntry::new("browser_platform", "Linux x86_64"),
        crate::frontier::HeaderEntry::new("browser_name", "Mozilla"),
        crate::frontier::HeaderEntry::new("browser_online", "true"),
        crate::frontier::HeaderEntry::new("app_language", "en"),
        crate::frontier::HeaderEntry::new("webcast_language", "en"),
        crate::frontier::HeaderEntry::new("tz_name", "Asia/Saigon"),
        crate::frontier::HeaderEntry::new("is_page_visible", "true"),
        crate::frontier::HeaderEntry::new("focus_state", "true"),
        crate::frontier::HeaderEntry::new("is_fullscreen", "false"),
        crate::frontier::HeaderEntry::new("history_len", "2"),
        crate::frontier::HeaderEntry::new("user_is_login", "true"),
        crate::frontier::HeaderEntry::new("data_collection_enabled", "true"),
        crate::frontier::HeaderEntry::new("from_appID", "1988"),
        crate::frontier::HeaderEntry::new("locale", "en"),
    ];
    if let Some(vfp) = session.get_cookie("s_v_web_id") {
        im_headers.push(crate::frontier::HeaderEntry::new("verifyFp", vfp));
    }
    if !session.user_agent.is_empty() {
        im_headers.push(crate::frontier::HeaderEntry::new(
            "user_agent",
            &session.user_agent,
        ));
    } else {
        im_headers.push(crate::frontier::HeaderEntry::new(
            "user_agent",
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
        ));
    }
    if let Some(ms) = session.get_cookie("msToken") {
        im_headers.push(crate::frontier::HeaderEntry::new("Web-Sdk-Ms-Token", ms));
    }

    let mut buf = Vec::new();
    encode_varint_field(1, 204, &mut buf); // cmd = 204
    encode_varint_field(2, 10013, &mut buf); // seq_id = 10013
    encode_string_field(3, "1.8.5", &mut buf); // sdk_version
    encode_string_field(4, "", &mut buf); // reserved
    encode_varint_field(5, 3, &mut buf); // inbox_type = 3
    encode_varint_field(6, 0, &mut buf); // status = 0
    encode_string_field(7, "feffaa1:master", &mut buf); // build_number
    encode_length_delimited_field(8, &field8_payload, &mut buf); // body
    encode_string_field(9, device_id, &mut buf); // device_id
    encode_string_field(11, "web", &mut buf); // token
    for h in &im_headers {
        h.encode_with_tag(15, &mut buf); // Field 15 metadata
    }
    encode_varint_field(18, 1, &mut buf); // auth_type = 1

    buf
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct SendMessageResponse {
    pub server_message_id: Option<u64>,
    pub status_code: Option<u32>,
    pub error_msg: Option<String>,
    pub check_code: Option<u64>,
    pub check_message: Option<String>,
    pub client_message_id: Option<String>,
}

impl SendMessageResponse {
    /// Returns true only if the response represents a plausible server acknowledgement:
    /// - server_message_id is Some(id) with id > 0
    /// - status_code is explicitly Some(0) (do NOT assume missing status_code means success!)
    /// - check_code is Some(0) or None (no risk control rejection)
    /// - error_msg is None or empty
    /// - if client_message_id is present in response, it must match expected_client_msg_id
    pub fn is_plausible_acknowledgement(&self, expected_client_msg_id: &str) -> bool {
        match self.server_message_id {
            Some(id) if id > 0 => {}
            _ => return false,
        }

        // Do not assume missing status_code means success
        match self.status_code {
            Some(0) => {}
            _ => return false,
        }

        if let Some(check) = self.check_code {
            if check != 0 {
                return false;
            }
        }

        if let Some(ref msg) = self.error_msg {
            if !msg.trim().is_empty() {
                return false;
            }
        }

        if let Some(ref cid) = self.client_message_id {
            if !cid.trim().is_empty() && !cid.eq_ignore_ascii_case(expected_client_msg_id) {
                return false;
            }
        }

        true
    }

    /// Alias to evaluate plausible server acknowledgement
    pub fn is_authoritative_success(&self, expected_client_msg_id: &str) -> bool {
        self.is_plausible_acknowledgement(expected_client_msg_id)
    }

    /// Returns true if the response indicates an explicit rejection or API error
    pub fn is_explicit_error(&self) -> bool {
        if let Some(status) = self.status_code {
            if status != 0 {
                return true;
            }
        }
        if let Some(check) = self.check_code {
            if check != 0 {
                return true;
            }
        }
        if let Some(ref msg) = self.error_msg {
            if !msg.trim().is_empty() {
                return true;
            }
        }
        false
    }
}

/// Decodes the response body from `/v1/message/send` (Protobuf or JSON fallback)
pub fn decode_send_message_response(buf: &[u8]) -> Result<SendMessageResponse, EngineError> {
    if buf.is_empty() {
        return Ok(SendMessageResponse::default());
    }

    // 1. Check for JSON error or payload
    if let Ok(s) = std::str::from_utf8(buf) {
        let trimmed = s.trim();
        if trimmed.starts_with('{') {
            if let Ok(v) = serde_json::from_str::<serde_json::Value>(trimmed) {
                let status_code = v
                    .get("status_code")
                    .and_then(|x| x.as_u64())
                    .map(|x| x as u32);
                let error_msg = v
                    .get("message")
                    .or_else(|| v.get("status_msg"))
                    .and_then(|x| x.as_str())
                    .map(|x| x.to_string());
                let server_msg_id = v
                    .get("server_message_id")
                    .or_else(|| v.get("msg_id"))
                    .and_then(|x| x.as_u64());
                let check_code = v.get("check_code").and_then(|x| x.as_u64());
                let check_message = v
                    .get("check_message")
                    .and_then(|x| x.as_str())
                    .map(|x| x.to_string());
                return Ok(SendMessageResponse {
                    server_message_id: server_msg_id,
                    status_code,
                    error_msg,
                    check_code,
                    check_message,
                    client_message_id: None,
                });
            }
        }
    }

    // 2. Parse as Protobuf
    let mut resp = SendMessageResponse::default();
    let mut offset = 0;
    while let Some((field_num, wire_type)) = decode_tag(buf, &mut offset)? {
        match (field_num, wire_type) {
            (1, WIRE_VARINT) => {
                let val = decode_varint(buf, &mut offset)?;
                if val > 1_000_000_000 {
                    resp.server_message_id = Some(val);
                } else {
                    resp.status_code = Some(val as u32);
                }
            }
            (2, WIRE_LENGTH_DELIMITED) => {
                let slice = decode_length_delimited(buf, &mut offset)?;
                if let Ok(s) = std::str::from_utf8(slice) {
                    resp.error_msg = Some(s.to_string());
                }
            }
            (3, WIRE_VARINT) => {
                let val = decode_varint(buf, &mut offset)?;
                if val > 1_000_000_000 {
                    resp.server_message_id = Some(val);
                } else if resp.status_code.is_none() {
                    resp.status_code = Some(val as u32);
                }
            }
            (4, WIRE_LENGTH_DELIMITED) => {
                let slice = decode_length_delimited(buf, &mut offset)?;
                if let Ok(s) = std::str::from_utf8(slice) {
                    resp.client_message_id = Some(s.to_string());
                }
            }
            (5, WIRE_LENGTH_DELIMITED) => {
                // Outer envelope wrapping inner SendMessageResponseBody
                let inner_bytes = decode_length_delimited(buf, &mut offset)?;
                if let Ok(inner) = decode_send_message_response(inner_bytes) {
                    if inner.server_message_id.is_some() {
                        resp.server_message_id = inner.server_message_id;
                    }
                    if inner.status_code.is_some() {
                        resp.status_code = inner.status_code;
                    }
                    if inner.error_msg.is_some() {
                        resp.error_msg = inner.error_msg;
                    }
                    if inner.check_code.is_some() {
                        resp.check_code = inner.check_code;
                    }
                    if inner.check_message.is_some() {
                        resp.check_message = inner.check_message;
                    }
                }
            }
            (6, WIRE_VARINT) => {
                resp.check_code = Some(decode_varint(buf, &mut offset)?);
            }
            (7, WIRE_LENGTH_DELIMITED) => {
                let slice = decode_length_delimited(buf, &mut offset)?;
                if let Ok(s) = std::str::from_utf8(slice) {
                    resp.check_message = Some(s.to_string());
                }
            }
            (fn_num, wt) => {
                skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
            }
        }
    }

    Ok(resp)
}
