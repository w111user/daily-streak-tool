use crate::frontier::FrontierFrame;
use crate::im_envelope::ImAckEnvelope;
use crate::types::EngineError;
use serde::{Deserialize, Serialize};

/// Service 609 Send Message Response payload (Field 100 inside IM ACK Envelope Field 6).
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct Service609AckResponse {
    /// Field 1: Server-assigned message ID / index (e.g. 7705090668809602568)
    pub server_message_id: u64,
    /// Field 3: Status code (0 = Success)
    pub status_code: u32,
    /// Field 4: Client message ID echo (UUIDv4)
    pub client_message_id: String,
    /// Field 5: Error code (0 = None)
    pub error_code: u32,
    /// Field 12: Delivery check code (1 = Delivered)
    pub check_code: u32,
}

impl Service609AckResponse {
    pub fn decode_from_payload(buf: &[u8]) -> Result<Self, EngineError> {
        let mut offset = 0;
        let mut body_bytes: Option<&[u8]> = None;

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(buf, &mut offset)? {
            match (field_num, wire_type) {
                (100, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    body_bytes = Some(crate::proto::decode_length_delimited(buf, &mut offset)?);
                    break;
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, buf, &mut offset)?;
                }
            }
        }

        let body = body_bytes.ok_or_else(|| {
            EngineError::ProtobufError("Missing Field 100 in Service 609 ACK body".to_string())
        })?;

        let mut b_offset = 0;
        let mut server_message_id = 0;
        let mut status_code = 0;
        let mut client_message_id = String::new();
        let mut error_code = 0;
        let mut check_code = 0;

        while let Some((field_num, wire_type)) = crate::proto::decode_tag(body, &mut b_offset)? {
            match (field_num, wire_type) {
                (1, crate::proto::WIRE_VARINT) => {
                    server_message_id = crate::proto::decode_varint(body, &mut b_offset)?;
                }
                (3, crate::proto::WIRE_VARINT) => {
                    status_code = crate::proto::decode_varint(body, &mut b_offset)? as u32;
                }
                (4, crate::proto::WIRE_LENGTH_DELIMITED) => {
                    client_message_id = crate::proto::decode_string(body, &mut b_offset)?;
                }
                (5, crate::proto::WIRE_VARINT) => {
                    error_code = crate::proto::decode_varint(body, &mut b_offset)? as u32;
                }
                (12, crate::proto::WIRE_VARINT) => {
                    check_code = crate::proto::decode_varint(body, &mut b_offset)? as u32;
                }
                (fn_num, wt) => {
                    crate::proto::skip_field_with_tag(fn_num, wt, body, &mut b_offset)?;
                }
            }
        }

        Ok(Self {
            server_message_id,
            status_code,
            client_message_id,
            error_code,
            check_code,
        })
    }
}

/// Verification result extracted from a valid server ACK frame.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct AckVerification {
    pub matched_seq_id: u64,
    pub client_message_id: String,
    pub server_message_id: u64,
    pub status_code: u32,
    pub status_message: String,
    pub check_code: u32,
    pub sender_uid: Option<u64>,
    pub is_verified_ack: bool,
}

/// Strictly correlates and verifies an incoming Frontier frame against the outgoing request.
pub fn verify_ack(
    req_seq_id: u64,
    req_client_msg_id: &str,
    frontier_frame: &FrontierFrame,
) -> Result<AckVerification, EngineError> {
    // 1. Seq ID must correlate exactly
    if frontier_frame.seq_id != req_seq_id {
        return Err(EngineError::VerificationFailed(format!(
            "Mismatched sequence ID: expected {}, got {}",
            req_seq_id, frontier_frame.seq_id
        )));
    }

    // 2. Outer header verification: code == "0"
    if let Some(code) = frontier_frame.ack_code() {
        if code != "0" {
            return Err(EngineError::VerificationFailed(format!(
                "Frontier ACK code nonzero: {code}"
            )));
        }
    }

    // 3. Decode inner IM ACK envelope (Field 8)
    let im_ack = ImAckEnvelope::decode(&frontier_frame.payload)?;
    if im_ack.status_code != 0 {
        return Err(EngineError::VerificationFailed(format!(
            "Inner IM envelope status nonzero: {} ({})",
            im_ack.status_code, im_ack.status_message
        )));
    }

    // 4. Decode Service 609 ACK body
    let s609 = Service609AckResponse::decode_from_payload(&im_ack.payload)?;

    // 5. Correlate client_message_id
    if s609.client_message_id != req_client_msg_id {
        return Err(EngineError::VerificationFailed(format!(
            "Mismatched client message ID: expected {}, got {}",
            req_client_msg_id, s609.client_message_id
        )));
    }

    // 6. Ensure server_message_id > 0
    if s609.server_message_id == 0 {
        return Err(EngineError::VerificationFailed(
            "Missing or zero server_message_id in Service 609 ACK response".to_string(),
        ));
    }

    // 7. Check status code in Service 609
    if s609.status_code != 0 {
        return Err(EngineError::VerificationFailed(format!(
            "Service 609 ACK status code nonzero: {}",
            s609.status_code
        )));
    }

    Ok(AckVerification {
        matched_seq_id: frontier_frame.seq_id,
        client_message_id: s609.client_message_id,
        server_message_id: s609.server_message_id,
        status_code: s609.status_code,
        status_message: im_ack.status_message,
        check_code: s609.check_code,
        sender_uid: im_ack.sender_uid,
        is_verified_ack: true,
    })
}
