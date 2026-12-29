use crate::transport::Transport;
use crate::types::{EngineError, RecipientProfile};
use serde::Deserialize;

#[derive(Debug, Deserialize)]
struct AvatarThumb {
    url_list: Option<Vec<String>>,
}

#[derive(Debug, Deserialize)]
struct Avatars {
    avatar_small: Option<AvatarThumb>,
    avatar_medium: Option<AvatarThumb>,
}

#[derive(Debug, Deserialize)]
struct UserProfileItem {
    user_id: Option<serde_json::Value>,
    user_id_str: Option<String>,
    unique_id: Option<String>,
    nick_name: Option<String>,
    avatars: Option<Avatars>,
    avatar_thumb: Option<AvatarThumb>,
    follow_status: Option<i32>,
}

#[derive(Debug, Deserialize)]
struct UserWrapper {
    im_user_profile: Option<UserProfileItem>,
}

#[derive(Debug, Deserialize)]
struct ProfileApiResponse {
    status_code: Option<i32>,
    status_msg: Option<String>,
    data: Option<Vec<UserProfileItem>>,
    users: Option<Vec<UserWrapper>>,
}

fn percent_encode(s: &str) -> String {
    let mut out = String::new();
    for b in s.bytes() {
        match b {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(b as char)
            }
            _ => out.push_str(&format!("%{:02X}", b)),
        }
    }
    out
}

pub struct RecipientResolver<'a> {
    transport: &'a Transport,
}

impl<'a> RecipientResolver<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self { transport }
    }

    pub fn normalize_username(username: &str) -> String {
        username.trim().trim_start_matches('@').to_lowercase()
    }

    pub async fn resolve_by_uids(
        &self,
        uids: &[String],
    ) -> Result<Vec<RecipientProfile>, EngineError> {
        let valid_uids: Vec<u64> = uids
            .iter()
            .map(|s| s.trim())
            .filter_map(|s| s.parse::<u64>().ok())
            .filter(|&id| id > 0)
            .collect();

        if valid_uids.is_empty() {
            return Ok(Vec::new());
        }

        let json_uids = serde_json::to_string(&valid_uids)
            .map_err(|e| EngineError::Internal(format!("Failed to serialize UIDs: {e}")))?;
        let encoded_uids = percent_encode(&json_uids);
        let url = format!(
            "https://www.tiktok.com/tiktok/v1/im/user/profile/?aid=1988&user_ids={encoded_uids}"
        );

        let resp: ProfileApiResponse = self.transport.get_json(&url, None).await?;
        if let Some(code) = resp.status_code {
            if code != 0 {
                return Err(EngineError::RecipientNotFound(format!(
                    "Profile API returned status_code {code}: {:?}",
                    resp.status_msg
                )));
            }
        }

        let mut items = Vec::new();
        if let Some(user_wrappers) = resp.users {
            for uw in user_wrappers {
                if let Some(item) = uw.im_user_profile {
                    items.push(item);
                }
            }
        }
        if let Some(direct_items) = resp.data {
            items.extend(direct_items);
        }

        let mut profiles = Vec::new();

        for item in items {
            let user_id = if let Some(uid_str) = item.user_id_str {
                uid_str
            } else if let Some(uid_val) = item.user_id {
                if let Some(s) = uid_val.as_str() {
                    s.to_string()
                } else if let Some(n) = uid_val.as_u64() {
                    n.to_string()
                } else {
                    continue;
                }
            } else {
                continue;
            };

            let unique_id = item.unique_id.unwrap_or_default();
            let nick_name = item.nick_name.unwrap_or_else(|| unique_id.clone());
            let avatar_url = item
                .avatars
                .and_then(|a| a.avatar_small.or(a.avatar_medium))
                .and_then(|t| t.url_list)
                .and_then(|list| list.into_iter().next())
                .or_else(|| {
                    item.avatar_thumb
                        .and_then(|t| t.url_list)
                        .and_then(|list| list.into_iter().next())
                });

            profiles.push(RecipientProfile {
                user_id,
                unique_id,
                nick_name,
                avatar_url,
                follow_status: item.follow_status,
            });
        }

        Ok(profiles)
    }

    pub async fn resolve_target(
        &self,
        identifier: &str,
        candidate_uids: &[String],
    ) -> Result<RecipientProfile, EngineError> {
        let norm_target = Self::normalize_username(identifier);

        // If identifier is pure digits and long enough (>= 15), it might be a direct UID
        if identifier.chars().all(|c| c.is_ascii_digit()) && identifier.len() >= 15 {
            let profiles = self.resolve_by_uids(&[identifier.to_string()]).await?;
            if let Some(p) = profiles.into_iter().next() {
                return Ok(p);
            }
        }

        // Query candidate UIDs
        if !candidate_uids.is_empty() {
            let profiles = self.resolve_by_uids(candidate_uids).await?;
            for profile in &profiles {
                if Self::normalize_username(&profile.unique_id) == norm_target {
                    return Ok(profile.clone());
                }
            }

            // UID-anchored username change: if candidate UID matches returned profile user_id,
            // treat the profile as authoritative even if unique_id has changed
            for profile in profiles {
                if candidate_uids.iter().any(|u| u.trim() == profile.user_id.trim()) {
                    return Ok(profile);
                }
            }
        }

        Err(EngineError::RecipientNotFound(format!(
            "Could not resolve recipient with handle/id '{identifier}' from profile API"
        )))
    }
}
