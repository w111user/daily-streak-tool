use crate::types::EngineError;
use reqwest::header::{HeaderMap, HeaderValue, ACCEPT, ACCEPT_LANGUAGE, COOKIE, USER_AGENT};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::fs;
use std::path::Path;

pub const DEFAULT_USER_AGENT: &str =
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RawCookie {
    pub name: String,
    pub value: String,
    pub domain: Option<String>,
    pub path: Option<String>,
}

#[derive(Debug, Clone)]
pub struct Session {
    pub cookies: HashMap<String, String>,
    pub user_agent: String,
    pub device_id: Option<String>,
}

impl Session {
    pub fn new(cookies: HashMap<String, String>, user_agent: Option<String>) -> Self {
        Self {
            cookies,
            user_agent: user_agent.unwrap_or_else(|| DEFAULT_USER_AGENT.to_string()),
            device_id: None,
        }
    }

    pub fn with_device_id(mut self, device_id: Option<String>) -> Self {
        self.device_id = device_id;
        self
    }

    pub fn set_device_id(&mut self, device_id: Option<String>) {
        self.device_id = device_id;
    }

    pub fn from_file<P: AsRef<Path>>(path: P) -> Result<Self, EngineError> {
        let content = fs::read_to_string(&path)
            .map_err(|e| EngineError::SessionExpired(format!("Failed to read cookie file: {e}")))?;

        Self::from_json_str(&content)
    }

    pub fn from_json_str(content: &str) -> Result<Self, EngineError> {
        let mut cookie_map = HashMap::new();
        let mut extracted_device_id = None;

        // Try parsing as list of Playwright/Puppeteer cookie objects
        if let Ok(cookie_list) = serde_json::from_str::<Vec<RawCookie>>(content) {
            for c in cookie_list {
                cookie_map.insert(c.name, c.value);
            }
        } else if let Ok(dict) = serde_json::from_str::<HashMap<String, serde_json::Value>>(content)
        {
            // Check top-level device identifiers
            if let Some(v) = dict
                .get("device_id")
                .or_else(|| dict.get("web_id"))
                .or_else(|| dict.get("user_unique_id"))
            {
                if let Some(s) = v.as_str() {
                    extracted_device_id = Some(s.to_string());
                }
            }

            // Check if it's a dictionary with nested cookies list (Playwright storageState format)
            if let Some(cookies_val) = dict.get("cookies").and_then(|v| v.as_array()) {
                if let Ok(cookie_list) = serde_json::from_value::<Vec<RawCookie>>(
                    serde_json::Value::Array(cookies_val.clone()),
                ) {
                    for c in cookie_list {
                        cookie_map.insert(c.name, c.value);
                    }
                }
            }

            // Check if it's a dictionary of string values or structured objects
            for (k, v) in dict {
                if let Some(s) = v.as_str() {
                    cookie_map.insert(k, s.to_string());
                } else if let Some(obj) = v.as_object() {
                    if let Some(val) = obj.get("value").and_then(|x| x.as_str()) {
                        cookie_map.insert(k, val.to_string());
                    }
                }
            }
        } else {
            return Err(EngineError::SessionExpired(
                "Unrecognized cookie JSON format. Expected list of cookie objects or key-value dictionary."
                    .to_string(),
            ));
        }

        if !cookie_map.contains_key("sessionid") && !cookie_map.contains_key("sessionid_ss") {
            return Err(EngineError::SessionExpired(
                "Missing 'sessionid' or 'sessionid_ss' in cookie data.".to_string(),
            ));
        }

        let mut sess = Self::new(cookie_map, None);
        sess.device_id = extracted_device_id;
        Ok(sess)
    }

    /// Resolves device_id in priority order:
    /// 1. Explicitly provided argument (from IPC request or configuration)
    /// 2. Session context device_id (from storageState or session JSON)
    /// 3. Authenticated session cookies (device_id, tt_device_id, web_id, wid)
    ///
    /// Never invents, randomizes, or falls back to an undocumented constant.
    pub fn resolve_device_id(&self, explicit_device_id: Option<&str>) -> Option<String> {
        if let Some(did) = explicit_device_id.filter(|s| !s.trim().is_empty()) {
            return Some(did.trim().to_string());
        }
        if let Some(did) = self.device_id.as_ref().filter(|s| !s.trim().is_empty()) {
            return Some(did.trim().to_string());
        }
        for cookie_name in &["device_id", "tt_device_id", "web_id", "wid"] {
            if let Some(did) = self
                .get_cookie(cookie_name)
                .filter(|s| !s.trim().is_empty())
            {
                return Some(did.trim().to_string());
            }
        }
        None
    }

    pub fn get_cookie(&self, name: &str) -> Option<&str> {
        self.cookies.get(name).map(|s| s.as_str())
    }

    pub fn cookie_header_value(&self) -> String {
        self.cookies
            .iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("; ")
    }

    pub fn default_headers(&self) -> Result<HeaderMap, EngineError> {
        let mut headers = HeaderMap::new();

        headers.insert(
            USER_AGENT,
            HeaderValue::from_str(&self.user_agent)
                .map_err(|e| EngineError::Internal(format!("Invalid User-Agent header: {e}")))?,
        );

        headers.insert(
            ACCEPT,
            HeaderValue::from_static("application/json, text/plain, */*"),
        );

        headers.insert(ACCEPT_LANGUAGE, HeaderValue::from_static("en-US,en;q=0.9"));

        let cookie_str = self.cookie_header_value();
        headers.insert(
            COOKIE,
            HeaderValue::from_str(&cookie_str)
                .map_err(|e| EngineError::Internal(format!("Invalid Cookie header: {e}")))?,
        );

        Ok(headers)
    }
}
