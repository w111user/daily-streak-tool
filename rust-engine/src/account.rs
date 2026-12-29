use crate::transport::Transport;
use crate::types::{AccountInfo, EngineError};
use serde::Deserialize;

#[derive(Debug, Deserialize)]
struct PassportData {
    user_id_str: Option<String>,
    user_id: Option<serde_json::Value>,
    username: Option<String>,
    screen_name: Option<String>,
    avatar_url: Option<String>,
    is_login: Option<bool>,
}

#[derive(Debug, Deserialize)]
struct PassportResponse {
    message: String,
    data: Option<PassportData>,
}

pub struct AccountClient<'a> {
    transport: &'a Transport,
}

impl<'a> AccountClient<'a> {
    pub fn new(transport: &'a Transport) -> Self {
        Self { transport }
    }

    pub async fn get_account_info(&self) -> Result<AccountInfo, EngineError> {
        let url = "https://www.tiktok.com/passport/web/account/info/?aid=1988";
        let resp: PassportResponse = self.transport.get_json(url, None).await?;

        if resp.message != "success" {
            return Err(EngineError::SessionExpired(format!(
                "Passport endpoint returned non-success message: '{}'",
                resp.message
            )));
        }

        let data = resp.data.ok_or_else(|| {
            EngineError::SessionExpired("Missing data payload in passport response".to_string())
        })?;

        let is_login = data.is_login.unwrap_or(true);
        if !is_login {
            return Err(EngineError::SessionExpired(
                "Passport response indicates user is not logged in (is_login: false)".to_string(),
            ));
        }

        let user_id = if let Some(uid_str) = data.user_id_str {
            uid_str
        } else if let Some(uid_val) = data.user_id {
            if let Some(s) = uid_val.as_str() {
                s.to_string()
            } else if let Some(n) = uid_val.as_u64() {
                n.to_string()
            } else {
                return Err(EngineError::SessionExpired(
                    "Missing valid user_id in passport response".to_string(),
                ));
            }
        } else {
            return Err(EngineError::SessionExpired(
                "Missing user_id in passport response".to_string(),
            ));
        };

        if user_id.trim().is_empty() || user_id == "0" {
            return Err(EngineError::SessionExpired(
                "user_id in passport response is empty or zero".to_string(),
            ));
        }

        let username = data.username.unwrap_or_default();
        let screen_name = data.screen_name.unwrap_or_else(|| username.clone());

        Ok(AccountInfo {
            user_id,
            username,
            screen_name,
            is_login,
            avatar_url: data.avatar_url,
        })
    }
}
