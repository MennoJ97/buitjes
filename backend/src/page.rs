//! The deployment's own address, written into the pages on their way out.
//!
//! The HTML in `frontend/` is shared by every deployment of this, but a few of
//! its tags can only name one: the canonical link, the link-preview card's
//! `og:url` / `og:image` / `og:site_name`, the JSON-LD `url`, and the analytics
//! tag. Crawlers and link unfurlers read the HTML as sent and run no script, so
//! filling these in from JavaScript — the way `site.js` adds the home link —
//! would leave every one of them empty for the readers they exist for.
//!
//! So the pages carry two kinds of marker, and this fills them in:
//!
//! ```html
//! <!--#if PUBLIC_URL-->
//! <link rel="canonical" href="{{PUBLIC_URL}}/">
//! <!--#endif-->
//! ```
//!
//! A region is kept, markers removed, only when every variable its `#if` names
//! is configured. Otherwise the whole region goes: a deployment that has not
//! said where it lives gets no canonical link rather than a placeholder, or
//! someone else's address. Regions do not nest. `{{NAME}}` is replaced by the
//! value; put one only inside a region that names it.
//!
//! The variables:
//!
//! - `PUBLIC_URL`        the `PUBLIC_URL` setting, without a trailing slash
//! - `PUBLIC_HOST`       its host name, without port (set whenever the URL is)
//! - `UMAMI_WEBSITE_ID`  the `UMAMI_WEBSITE_ID` setting
//! - `UMAMI_SCRIPT_URL`  `UMAMI_SCRIPT_URL`, or `/_u/script.js` by default
//!
//! Every value is checked against a short list of characters before it is
//! accepted, so none of them can close an attribute, open a tag or end the
//! JSON-LD block it is written into. A rejected value is logged and treated as
//! unset.

use std::collections::HashMap;
use tracing::{info, warn};

const IF_OPEN: &str = "<!--#if ";
const IF_CLOSE: &str = "-->";
const ENDIF: &str = "<!--#endif-->";

/// Where Umami's script is fetched from when `UMAMI_SCRIPT_URL` is unset: the
/// same origin, under a path a reverse proxy forwards to Umami. Same-origin
/// keeps a `script-src 'self'` policy as it is, and Umami posts its beacons
/// next to wherever its script came from, so nothing else needs configuring.
const DEFAULT_UMAMI_SCRIPT: &str = "/_u/script.js";

/// The configured values, by the name the pages use for them. Unset or
/// rejected settings are simply absent.
#[derive(Debug, Default)]
pub struct Vars(HashMap<&'static str, String>);

impl Vars {
    pub fn from_env() -> Self {
        let get = |name: &str| std::env::var(name).unwrap_or_default();
        let vars = Self::from_settings(
            &get("PUBLIC_URL"),
            &get("UMAMI_WEBSITE_ID"),
            &get("UMAMI_SCRIPT_URL"),
        );
        match vars.get("PUBLIC_URL") {
            Some(url) => info!(url = %url, "public URL set: canonical and link-preview tags enabled"),
            None => info!("PUBLIC_URL unset: pages go out without canonical, link-preview or analytics tags"),
        }
        if vars.get("UMAMI_WEBSITE_ID").is_some() {
            if vars.get("PUBLIC_URL").is_some() {
                info!(script = %vars.get("UMAMI_SCRIPT_URL").unwrap_or_default(), "Umami analytics tag enabled");
            } else {
                // data-domains is what stops a copy running on a laptop from
                // reporting into the production site's numbers, so the tag
                // does not go out without it.
                warn!("UMAMI_WEBSITE_ID is set but PUBLIC_URL is not; no analytics tag will be served");
            }
        }
        vars
    }

    /// The parsing half of `from_env`, apart from the environment so tests can
    /// reach it. Logs what it refuses.
    pub fn from_settings(public_url: &str, umami_id: &str, umami_script: &str) -> Self {
        let mut vars = HashMap::new();

        let public_url = public_url.trim();
        if !public_url.is_empty() {
            match parse_public_url(public_url) {
                Some((url, host)) => {
                    vars.insert("PUBLIC_URL", url);
                    vars.insert("PUBLIC_HOST", host);
                }
                None => warn!(
                    url = %public_url,
                    "PUBLIC_URL is not a plain http(s) URL with no query or fragment; it is ignored"
                ),
            }
        }

        let umami_id = umami_id.trim();
        if !umami_id.is_empty() {
            if umami_id.chars().all(|c| c.is_ascii_hexdigit() || c == '-') {
                vars.insert("UMAMI_WEBSITE_ID", umami_id.to_string());
            } else {
                warn!(id = %umami_id, "UMAMI_WEBSITE_ID is not a UUID; no analytics tag will be served");
            }
        }

        let umami_script = match umami_script.trim() {
            "" => DEFAULT_UMAMI_SCRIPT,
            configured => configured,
        };
        if is_script_url(umami_script) {
            vars.insert("UMAMI_SCRIPT_URL", umami_script.to_string());
        } else {
            warn!(
                url = %umami_script,
                "UMAMI_SCRIPT_URL must be an absolute path or an http(s) URL; no analytics tag will be served"
            );
        }

        Self(vars)
    }

    fn get(&self, name: &str) -> Option<&str> {
        self.0.get(name).map(String::as_str)
    }
}

/// Characters a value may use. Enough for any URL this needs — including
/// percent-escapes, ports, userinfo-free IPv6 hosts and a path prefix — and
/// none that mean anything to HTML or to the JSON string the URL sits in.
fn url_safe(value: &str) -> bool {
    !value.is_empty()
        && value
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "-._~:/%[]".contains(c))
}

/// `PUBLIC_URL` as `(url without a trailing slash, host name)`.
///
/// A path is allowed — buitjes serves its pages by relative URL, so it works
/// under a prefix — but no query, fragment or userinfo: the pages append to
/// this, and `https://x/?a=1/og.png` is not an address.
fn parse_public_url(raw: &str) -> Option<(String, String)> {
    if !url_safe(raw) {
        return None;
    }
    let rest = ["https://", "http://"].into_iter().find_map(|scheme| {
        let head = raw.get(..scheme.len())?;
        head.eq_ignore_ascii_case(scheme).then(|| &raw[scheme.len()..])
    })?;
    let authority = rest.split('/').next().unwrap_or_default();
    // Port off, brackets kept on an IPv6 literal: this is what Umami compares
    // against `location.hostname`, and what a link preview shows as the site.
    let host = match authority.strip_prefix('[') {
        Some(v6) => format!("[{}]", v6.split(']').next()?),
        None => authority.split(':').next()?.to_string(),
    };
    if host.is_empty() || host == "[]" {
        return None;
    }
    Some((raw.trim_end_matches('/').to_string(), host.to_ascii_lowercase()))
}

/// Same-origin path or an http(s) URL, and nothing a browser would read as
/// another scheme or another host by accident (`//evil.example/x`).
fn is_script_url(value: &str) -> bool {
    url_safe(value)
        && if value.starts_with('/') {
            !value.starts_with("//")
        } else {
            parse_public_url(value).is_some()
        }
}

/// Fill the markers in one page.
///
/// A malformed region (an `#if` with no `#endif`) is left exactly as written
/// from that point on, markers and all: they are comments, so the page still
/// renders, and dropping the rest of it over a typo would be far worse. The
/// tests in this module render every shipped page to catch that before a
/// deploy does.
pub fn render(page: &str, vars: &Vars) -> String {
    let mut out = String::with_capacity(page.len());
    let mut rest = page;

    while let Some(start) = rest.find(IF_OPEN) {
        let after_open = &rest[start + IF_OPEN.len()..];
        let Some(names_end) = after_open.find(IF_CLOSE) else {
            warn!("page has an unterminated <!--#if marker; left as is");
            break;
        };
        let body_and_rest = &after_open[names_end + IF_CLOSE.len()..];
        let Some(body_end) = body_and_rest.find(ENDIF) else {
            warn!("page has an <!--#if with no <!--#endif-->; left as is");
            break;
        };

        let names = &after_open[..names_end];
        let keep = names.split_whitespace().all(|name| vars.get(name).is_some());
        let body = &body_and_rest[..body_end];
        let after = &body_and_rest[body_end + ENDIF.len()..];

        // A marker on a line of its own takes the line with it, so the page
        // comes out indented as it was written, with no blank lines left over.
        let (before, open_line) = split_marker_line(&rest[..start]);
        out.push_str(before);
        let after = skip_line_end(after, open_line);
        if keep {
            let body = skip_line_end(body, open_line);
            let body = if open_line {
                trim_trailing_indent(body)
            } else {
                body
            };
            out.push_str(&substitute(body, vars));
        }
        rest = after;
    }

    out.push_str(rest);
    out
}

/// Split off trailing spaces and tabs back to a newline (or the start). The
/// bool says whether the marker started its line.
fn split_marker_line(text: &str) -> (&str, bool) {
    let trimmed = text.trim_end_matches([' ', '\t']);
    if trimmed.is_empty() || trimmed.ends_with('\n') {
        (trimmed, true)
    } else {
        (text, false)
    }
}

fn skip_line_end(text: &str, own_line: bool) -> &str {
    if !own_line {
        return text;
    }
    text.strip_prefix("\r\n")
        .or_else(|| text.strip_prefix('\n'))
        .unwrap_or(text)
}

/// The indentation in front of the `#endif` marker, which belongs to its line.
fn trim_trailing_indent(text: &str) -> &str {
    let trimmed = text.trim_end_matches([' ', '\t']);
    if trimmed.ends_with('\n') {
        trimmed
    } else {
        text
    }
}

fn substitute(text: &str, vars: &Vars) -> String {
    let mut out = text.to_string();
    for (name, value) in &vars.0 {
        out = out.replace(&format!("{{{{{name}}}}}"), value);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{parse_public_url, render, Vars};

    fn production() -> Vars {
        Vars::from_settings(
            "https://weather.example.nl/",
            "5db1bbe6-77d1-4e22-93b8-75728d1d619f",
            "",
        )
    }

    #[test]
    fn a_region_is_kept_only_when_every_variable_it_names_is_set() {
        let page = "<head>\n    <!--#if PUBLIC_URL-->\n    <link href=\"{{PUBLIC_URL}}/\">\n    <!--#endif-->\n    <!--#if PUBLIC_URL UMAMI_WEBSITE_ID-->\n    <script data-id=\"{{UMAMI_WEBSITE_ID}}\" data-domains=\"{{PUBLIC_HOST}}\"></script>\n    <!--#endif-->\n</head>\n";

        assert_eq!(
            render(page, &production()),
            "<head>\n    <link href=\"https://weather.example.nl/\">\n    <script data-id=\"5db1bbe6-77d1-4e22-93b8-75728d1d619f\" data-domains=\"weather.example.nl\"></script>\n</head>\n"
        );
        assert_eq!(
            render(page, &Vars::from_settings("https://weather.example.nl", "", "")),
            "<head>\n    <link href=\"https://weather.example.nl/\">\n</head>\n"
        );
        assert_eq!(render(page, &Vars::default()), "<head>\n</head>\n");
    }

    #[test]
    fn an_inline_region_leaves_the_text_around_it_alone() {
        let page = "a <!--#if PUBLIC_URL-->[{{PUBLIC_HOST}}]<!--#endif--> b";
        assert_eq!(render(page, &production()), "a [weather.example.nl] b");
        assert_eq!(render(page, &Vars::default()), "a  b");
    }

    #[test]
    fn a_broken_region_is_left_as_written_rather_than_eating_the_page() {
        let page = "a\n<!--#if PUBLIC_URL-->\n<p>{{PUBLIC_URL}}</p>\n</html>\n";
        assert_eq!(render(page, &Vars::default()), page);
    }

    #[test]
    fn public_url_accepts_plain_http_urls_and_derives_the_host() {
        for (raw, url, host) in [
            ("https://weather.example.nl", "https://weather.example.nl", "weather.example.nl"),
            ("https://weather.example.nl/", "https://weather.example.nl", "weather.example.nl"),
            ("HTTP://Weather.Example.nl:8080/rain/", "HTTP://Weather.Example.nl:8080/rain", "weather.example.nl"),
            ("http://[::1]:3000", "http://[::1]:3000", "[::1]"),
        ] {
            assert_eq!(
                parse_public_url(raw),
                Some((url.to_string(), host.to_string())),
                "{raw:?}"
            );
        }
    }

    #[test]
    fn public_url_refuses_anything_that_could_break_out_of_a_tag() {
        for raw in [
            "weather.example.nl",
            "javascript:alert(1)",
            "https://",
            "https:///x",
            "https://a.example\"><script>",
            "https://a.example/</script>",
            "https://a.example/?q=1",
            "https://a.example/#top",
            "https://user@a.example",
            "https://a.example/ x",
        ] {
            assert_eq!(parse_public_url(raw), None, "should refuse {raw:?}");
        }
    }

    #[test]
    fn umami_settings_are_checked_too() {
        let vars = Vars::from_settings("https://a.example", "not a uuid\"", "//evil.example/s.js");
        assert_eq!(vars.get("UMAMI_WEBSITE_ID"), None);
        assert_eq!(vars.get("UMAMI_SCRIPT_URL"), None);

        let vars = Vars::from_settings("", "5DB1BBE6-77d1-4e22-93b8-75728d1d619f", "");
        assert_eq!(vars.get("UMAMI_SCRIPT_URL"), Some("/_u/script.js"));
        assert!(vars.get("UMAMI_WEBSITE_ID").is_some());

        let vars = Vars::from_settings("", "", "https://stats.example/script.js");
        assert_eq!(vars.get("UMAMI_SCRIPT_URL"), Some("https://stats.example/script.js"));
    }

    /// Every page the image ships, and the two crawler files, rendered both ways: whatever is configured,
    /// no marker or unfilled `{{…}}` may reach a browser. This is also what
    /// catches a typo'd `#endif` in the HTML.
    #[test]
    fn the_shipped_pages_render_clean_configured_or_not() {
        let dir = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../frontend");
        let mut seen = 0;
        for entry in std::fs::read_dir(&dir).expect("frontend/ next to backend/") {
            let path = entry.unwrap().path();
            let name = path.file_name().and_then(|n| n.to_str()).unwrap_or_default();
            if !(name.ends_with(".html") || name == "robots.txt" || name == "sitemap.xml") {
                continue;
            }
            seen += 1;
            let page = std::fs::read_to_string(&path).unwrap();
            for vars in [production(), Vars::default()] {
                let out = render(&page, &vars);
                for leftover in ["<!--#", "{{"] {
                    assert!(!out.contains(leftover), "{} leaves {leftover:?}", path.display());
                }
            }
            let configured = render(&page, &production());
            let bare = render(&page, &Vars::default());
            assert!(!bare.contains("weather.example.nl"));
            if page.contains("{{PUBLIC_URL}}") {
                assert!(configured.contains("https://weather.example.nl/"), "{}", path.display());
            }
        }
        assert!(seen >= 5, "found only {seen} pages in {}", dir.display());
    }
}
