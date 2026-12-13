use daily_streak_engine::session::Session;

#[test]
fn test_session_from_playwright_cookie_list() {
    let json = r#"[
        {"name": "sessionid", "value": "test_sess_123", "domain": ".tiktok.com", "path": "/"},
        {"name": "sessionid_ss", "value": "test_sess_ss_123", "domain": ".tiktok.com", "path": "/"},
        {"name": "uid_tt", "value": "69123456789", "domain": ".tiktok.com", "path": "/"},
        {"name": "sid_guard", "value": "guard_abc", "domain": ".tiktok.com", "path": "/"}
    ]"#;

    let session = Session::from_json_str(json).expect("parse playwright cookies");
    assert_eq!(session.get_cookie("sessionid"), Some("test_sess_123"));
    assert_eq!(session.get_cookie("uid_tt"), Some("69123456789"));

    let headers = session.default_headers().expect("default headers");
    assert!(headers.contains_key("cookie"));
    assert!(headers.contains_key("user-agent"));
}

#[test]
fn test_session_from_dictionary() {
    let json = r#"{
        "sessionid": "dict_sess_456",
        "sid_guard": "dict_guard",
        "uid_tt": "987654321"
    }"#;

    let session = Session::from_json_str(json).expect("parse dictionary cookies");
    assert_eq!(session.get_cookie("sessionid"), Some("dict_sess_456"));
    assert_eq!(session.get_cookie("uid_tt"), Some("987654321"));
}

#[test]
fn test_session_missing_sessionid_fails() {
    let json = r#"[
        {"name": "other_cookie", "value": "value_123"}
    ]"#;

    let err = Session::from_json_str(json).unwrap_err();
    let msg = err.to_string();
    assert!(msg.contains("Missing 'sessionid'"));
}

#[test]
fn test_session_from_edit_this_cookie_format_with_ttwid() {
    let json = r#"[
        {"id": 1, "name": "sessionid", "value": "test_sess_123", "domain": ".tiktok.com", "path": "/", "expirationDate": 1800000000, "hostOnly": false, "httpOnly": true, "sameSite": "no_restriction", "secure": true, "session": false, "storeId": "0"},
        {"id": 2, "name": "ttwid", "value": "1%7Ctoken123%7C1794030124%7Csig123", "domain": ".tiktok.com", "path": "/", "expirationDate": 1825566124, "hostOnly": false, "httpOnly": true, "sameSite": "no_restriction", "secure": true, "session": false, "storeId": "0"}
    ]"#;

    let session = Session::from_json_str(json).expect("parse edit this cookie");
    assert_eq!(session.get_cookie("sessionid"), Some("test_sess_123"));
    assert_eq!(
        session.get_cookie("ttwid"),
        Some("1%7Ctoken123%7C1794030124%7Csig123")
    );

    let ws = daily_streak_engine::websocket::WebSocketSender::new(&session);
    let url = ws.build_gateway_url().expect("build gateway url");
    assert!(url.contains("ttwid=1%7Ctoken123%7C1794030124%7Csig123"));
    assert!(!url.contains("%257C"));
}
