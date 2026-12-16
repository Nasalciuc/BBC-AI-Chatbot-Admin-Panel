//! The device and the robots, read from the user agent (the engine reads it; the SDK sends neither).

/// The `device` column's value: "mobile", "tablet", "desktop" or "other".
pub fn of(user_agent: &str) -> &'static str {
    let ua = user_agent;
    let android = ua.contains("Android");
    if ua.contains("iPad")
        || ua.contains("Tablet")
        || ua.contains("PlayBook")
        || ua.contains("Silk/")
        || (android && !ua.contains("Mobile"))
    {
        "tablet"
    } else if ua.contains("Mobi")
        || ua.contains("iPhone")
        || ua.contains("iPod")
        || android
        || ua.contains("BlackBerry")
        || ua.contains("Opera Mini")
        || ua.contains("IEMobile")
    {
        "mobile"
    } else if ua.contains("Windows NT") || ua.contains("Macintosh") || ua.contains("X11") || ua.contains("CrOS") {
        "desktop"
    } else {
        "other"
    }
}

/// A robot, a script or a headless browser: its events are not a visit's.
pub fn is_robot(user_agent: &str) -> bool {
    let ua = user_agent.to_ascii_lowercase();
    ua.is_empty()
        || [
            "bot",
            "crawl",
            "spider",
            "slurp",
            "headless",
            "lighthouse",
            "facebookexternalhit",
            "python-requests",
            "curl/",
            "wget/",
            "go-http-client",
            "axios/",
            "node-fetch",
            "preview",
        ]
        .iter()
        .any(|word| ua.contains(word))
}

#[cfg(test)]
mod tests {
    use super::*;

    const IPHONE: &str = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1";
    const PIXEL: &str = "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Mobile Safari/537.36";
    const TAB: &str =
        "Mozilla/5.0 (Linux; Android 14; SM-X710) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36";
    const IPAD: &str = "Mozilla/5.0 (iPad; CPU OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1";
    const MAC: &str = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36";
    const WIN: &str =
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36";

    #[test]
    fn devices() {
        assert_eq!(of(IPHONE), "mobile");
        assert_eq!(of(PIXEL), "mobile");
        assert_eq!(of(TAB), "tablet");
        assert_eq!(of(IPAD), "tablet");
        assert_eq!(of(MAC), "desktop");
        assert_eq!(of(WIN), "desktop");
        assert_eq!(of("something else"), "other");
    }

    #[test]
    fn robots() {
        assert!(is_robot("Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"));
        assert!(is_robot("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 HeadlessChrome/131.0 Safari/537.36"));
        assert!(is_robot("curl/8.5.0"));
        assert!(is_robot(""));
        for ua in [IPHONE, PIXEL, TAB, IPAD, MAC, WIN] {
            assert!(!is_robot(ua), "{ua}");
        }
    }
}
