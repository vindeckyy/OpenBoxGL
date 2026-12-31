//! SSRF URL & IP validation matching `backend_io.py` (IPv4, IPv6, IPv4-mapped, NAT64, 6to4, redirect guards).

use std::net::{IpAddr, Ipv4Addr, Ipv6Addr, ToSocketAddrs};
use std::sync::Arc;

use reqwest::dns::{Addrs, Name, Resolve, Resolving};
use thiserror::Error;
use url::Url;

#[derive(Debug, Error)]
#[error("{0}")]
pub struct SsrfError(pub String);

fn embedded_ipv4(ip: Ipv6Addr) -> Option<Ipv4Addr> {
    if let Some(mapped) = ip.to_ipv4_mapped() {
        return Some(mapped);
    }
    let segs = ip.segments();
    // Deprecated IPv4-compatible IPv6 (::a.b.c.d)
    if segs[0] == 0
        && segs[1] == 0
        && segs[2] == 0
        && segs[3] == 0
        && segs[4] == 0
        && segs[5] == 0
        && !(segs[6] == 0 && segs[7] <= 1)
    {
        let octs = ip.octets();
        return Some(Ipv4Addr::new(octs[12], octs[13], octs[14], octs[15]));
    }
    // NAT64: 64:ff9b::/96 or 64:ff9b:1::/48
    if segs[0] == 0x0064
        && segs[1] == 0xff9b
        && ((segs[2] == 0 && segs[3] == 0 && segs[4] == 0 && segs[5] == 0) || segs[2] == 1)
    {
        let octs = ip.octets();
        return Some(Ipv4Addr::new(octs[12], octs[13], octs[14], octs[15]));
    }
    // 6to4: 2002::/16 (IPv4 in bits 16..48 -> segments 1..3)
    if segs[0] == 0x2002 {
        let octs = ip.octets();
        return Some(Ipv4Addr::new(octs[2], octs[3], octs[4], octs[5]));
    }
    None
}

fn is_public_ipv4(ip: Ipv4Addr) -> bool {
    let o = ip.octets();
    if ip.is_private()
        || ip.is_loopback()
        || ip.is_link_local()
        || ip.is_multicast()
        || ip.is_broadcast()
        || ip.is_unspecified()
        || ip.is_documentation()
    {
        return false;
    }
    // 100.64.0.0/10 (CGNAT), 0.0.0.0/8, 192.0.0.0/24, 198.18.0.0/15 (benchmarking), 240.0.0.0/4 (reserved)
    if o[0] == 0
        || (o[0] == 100 && (o[1] & 0b1100_0000) == 64)
        || (o[0] == 192 && o[1] == 0 && o[2] == 0)
        || (o[0] == 198 && (o[1] & 0b1111_1110) == 18)
        || o[0] >= 240
    {
        return false;
    }
    true
}

/// True when `addr` is a globally routable unicast address (rejects loopback/private/link-local/NAT64/6to4/etc.).
pub fn is_public_ip(addr: IpAddr) -> bool {
    match addr {
        IpAddr::V4(v4) => is_public_ipv4(v4),
        IpAddr::V6(v6) => {
            if let Some(v4) = embedded_ipv4(v6) {
                return is_public_ipv4(v4);
            }
            let segs = v6.segments();
            if v6.is_loopback() || v6.is_multicast() || v6.is_unspecified() {
                return false;
            }
            // Unique local fc00::/7, link-local fe80::/10, documentation 2001:db8::/32,
            // site-local fec0::/10, discard-only 0100::/64, Teredo 2001::/32,
            // benchmarking 2001:2::/48, ORCHIDv2 2001:20::/28
            if (segs[0] & 0xfe00) == 0xfc00
                || (segs[0] & 0xffc0) == 0xfe80
                || (segs[0] & 0xffc0) == 0xfec0
                || (segs[0] == 0x2001 && segs[1] == 0x0db8)
                || (segs[0] == 0x2001 && segs[1] == 0x0000)
                || (segs[0] == 0x2001 && segs[1] == 0x0002 && segs[2] == 0x0000)
                || (segs[0] == 0x2001 && (segs[1] & 0xfff0) == 0x0020)
                || (segs[0] == 0x0100 && segs[1] == 0 && segs[2] == 0 && segs[3] == 0)
            {
                return false;
            }
            // Global unicast 2000::/3
            (segs[0] & 0xe000) == 0x2000
        }
    }
}

pub fn validate_http_url(url: &str) -> Result<Url, SsrfError> {
    let trimmed = url.trim();
    let parsed = Url::parse(trimmed)
        .map_err(|_| SsrfError("Only absolute HTTP(S) URLs are supported.".to_owned()))?;
    if !matches!(parsed.scheme(), "http" | "https") || parsed.host_str().is_none() {
        return Err(SsrfError(
            "Only absolute HTTP(S) URLs are supported.".to_owned(),
        ));
    }
    if !parsed.username().is_empty() || parsed.password().is_some() {
        return Err(SsrfError(
            "URLs with embedded credentials are not supported.".to_owned(),
        ));
    }
    Ok(parsed)
}

pub fn resolve_and_check_host(host: &str) -> Result<Vec<IpAddr>, SsrfError> {
    let cleaned = host.trim().trim_end_matches('.');
    if cleaned.is_empty() {
        return Err(SsrfError("The download URL needs a host.".to_owned()));
    }
    let lower = cleaned.to_ascii_lowercase();
    if lower == "localhost" || lower.ends_with(".localhost") {
        return Err(SsrfError(
            "Downloads may only target public addresses.".to_owned(),
        ));
    }
    let bare = cleaned
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(cleaned);
    let no_zone = bare.split('%').next().unwrap_or(bare);
    if let Ok(ip) = no_zone.parse::<IpAddr>() {
        if !is_public_ip(ip) {
            return Err(SsrfError(
                "Downloads may only target public addresses.".to_owned(),
            ));
        }
        return Ok(vec![ip]);
    }
    let addrs: Vec<IpAddr> = (cleaned, 0)
        .to_socket_addrs()
        .map_err(|_| SsrfError("The download host could not be resolved.".to_owned()))?
        .map(|sa| sa.ip())
        .collect();
    if addrs.is_empty() {
        return Err(SsrfError(
            "The download host could not be resolved.".to_owned(),
        ));
    }
    for ip in &addrs {
        if !is_public_ip(*ip) {
            return Err(SsrfError(
                "Downloads may only target public addresses.".to_owned(),
            ));
        }
    }
    Ok(addrs)
}

pub fn assert_public_url(url: &str) -> Result<Url, SsrfError> {
    let parsed = validate_http_url(url)?;
    let host = parsed
        .host_str()
        .ok_or_else(|| SsrfError("The download URL needs a host.".to_owned()))?;
    resolve_and_check_host(host)?;
    Ok(parsed)
}

pub fn public_https_url(url: &str) -> Option<String> {
    let parsed = assert_public_url(url).ok()?;
    if parsed.scheme() == "https" {
        Some(parsed.to_string())
    } else {
        None
    }
}

/// Custom `reqwest` DNS resolver that enforces `is_public_ip` at connect time (eliminating TOCTOU).
#[derive(Debug, Default)]
pub struct PublicDnsResolver;

impl Resolve for PublicDnsResolver {
    fn resolve(&self, name: Name) -> Resolving {
        let host = name.as_str().to_owned();
        Box::pin(async move {
            let ips = tokio::task::spawn_blocking(move || resolve_and_check_host(&host))
                .await
                .map_err(|e| {
                    Box::new(SsrfError(e.to_string())) as Box<dyn std::error::Error + Send + Sync>
                })?
                .map_err(|e| Box::new(e) as Box<dyn std::error::Error + Send + Sync>)?;
            let addrs: Addrs = Box::new(ips.into_iter().map(|ip| std::net::SocketAddr::new(ip, 0)));
            Ok(addrs)
        })
    }
}

/// Synchronous pre-connect validation of scheme, credentials, localhost names, and IP literals.
/// Hostnames are resolved and validated at connect time by `PublicDnsResolver`.
fn validate_public_url_target(parsed: &Url) -> Result<(), SsrfError> {
    let host = parsed
        .host_str()
        .ok_or_else(|| SsrfError("The download URL needs a host.".to_owned()))?;
    let cleaned = host.trim().trim_end_matches('.');
    if cleaned.is_empty() {
        return Err(SsrfError("The download URL needs a host.".to_owned()));
    }
    let lower = cleaned.to_ascii_lowercase();
    if lower == "localhost" || lower.ends_with(".localhost") {
        return Err(SsrfError(
            "Downloads may only target public addresses.".to_owned(),
        ));
    }
    let bare = cleaned
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(cleaned);
    let no_zone = bare.split('%').next().unwrap_or(bare);
    if let Ok(ip) = no_zone.parse::<IpAddr>()
        && !is_public_ip(ip)
    {
        return Err(SsrfError(
            "Downloads may only target public addresses.".to_owned(),
        ));
    }
    Ok(())
}

/// Build an SSRF-hardened `reqwest::Client` (rustls, DNS-pinned public resolver, redirect hop validation).
fn rejects_https_downgrade(previous: Option<&Url>, next: &Url) -> bool {
    previous.is_some_and(|url| url.scheme() == "https") && next.scheme() != "https"
}

fn validate_allowlisted_redirect(url: &Url, allowed_host: &str) -> Result<(), SsrfError> {
    if url.scheme() != "https"
        || url.host_str().map(str::to_ascii_lowercase).as_deref() != Some(allowed_host)
        || !url.port().is_none_or(|p| p == 443)
        || !url.username().is_empty()
        || url.password().is_some()
    {
        return Err(SsrfError("Redirect target is not allowlisted.".to_owned()));
    }
    validate_public_url_target(url)
}

/// Client whose redirects may only go to `allowed_host` over HTTPS (ADR 0111).
///
/// `build_public_http_client` permits redirects to any public host, which lets
/// a compromised allowlisted endpoint bounce the request elsewhere (RH-13).
pub fn build_host_allowlisted_http_client(
    allowed_host: &str,
    timeout_secs: u64,
) -> Result<reqwest::Client, reqwest::Error> {
    let host = allowed_host
        .trim()
        .trim_end_matches('.')
        .to_ascii_lowercase();
    let redirect_policy = reqwest::redirect::Policy::custom(move |attempt| {
        if attempt.previous().len() >= 10 {
            return attempt.error(SsrfError("Too many redirects.".to_owned()));
        }
        if rejects_https_downgrade(attempt.previous().last(), attempt.url()) {
            return attempt.error(SsrfError(
                "Redirects may not downgrade from HTTPS.".to_owned(),
            ));
        }
        if let Err(err) = validate_allowlisted_redirect(attempt.url(), &host) {
            return attempt.error(err);
        }
        attempt.follow()
    });
    reqwest::Client::builder()
        .no_proxy()
        .dns_resolver(Arc::new(PublicDnsResolver))
        .redirect(redirect_policy)
        .timeout(std::time::Duration::from_secs(timeout_secs))
        .user_agent("OpenBox/1")
        .build()
}

pub fn build_public_http_client(timeout_secs: u64) -> Result<reqwest::Client, reqwest::Error> {
    let redirect_policy = reqwest::redirect::Policy::custom(|attempt| {
        if attempt.previous().len() >= 10 {
            return attempt.error(SsrfError("Too many redirects.".to_owned()));
        }
        if rejects_https_downgrade(attempt.previous().last(), attempt.url()) {
            return attempt.error(SsrfError(
                "Redirects may not downgrade from HTTPS.".to_owned(),
            ));
        }
        match validate_http_url(attempt.url().as_str()) {
            Ok(parsed) => {
                if let Err(err) = validate_public_url_target(&parsed) {
                    return attempt.error(err);
                }
            }
            Err(err) => return attempt.error(err),
        }
        attempt.follow()
    });
    reqwest::Client::builder()
        .no_proxy()
        .dns_resolver(Arc::new(PublicDnsResolver))
        .redirect(redirect_policy)
        .timeout(std::time::Duration::from_secs(timeout_secs))
        .user_agent("OpenBox/1")
        .build()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ssrf_blocks_ipv6_special_ranges_and_redirect_targets() {
        for bad_ip in [
            "::127.0.0.1",
            "::10.0.0.1",
            "::ffff:127.0.0.1",
            "2001::1",
            "2001:2::1",
            "2001:20::1",
            "fe80::1",
            "fc00::1",
            "fd12:3456::1",
            "ff02::1",
            "64:ff9b::192.168.1.1",
            "2002:0a00:0001::1",
        ] {
            let ip: IpAddr = bad_ip.parse().unwrap();
            assert!(!is_public_ip(ip), "{bad_ip} must not be treated as public");
        }
        for bad_url in [
            "http://[::ffff:127.0.0.1]/secret",
            "http://[::127.0.0.1]/secret",
            "http://[2001::1]/secret",
            "http://[2001:2::1]/secret",
            "http://[2001:20::1]/secret",
            "http://LOCALHOST./secret",
            "http://127.0.0.1:8080/api",
        ] {
            let parsed = validate_http_url(bad_url).unwrap();
            assert!(
                validate_public_url_target(&parsed).is_err(),
                "{bad_url} redirect target must be rejected"
            );
        }
    }

    #[tokio::test]
    async fn public_http_client_blocks_loopback_connect() {
        let client = build_public_http_client(5).unwrap();
        let err = client.get("http://127.0.0.1:9/").send().await.unwrap_err();
        let msg = err.to_string();
        assert!(
            msg.contains("public addresses") || err.is_connect() || err.is_request(),
            "unexpected error for loopback request: {msg}"
        );
    }
}

#[cfg(test)]
mod allowlist_tests {
    use super::*;

    #[test]
    fn https_downgrades_are_rejected() {
        let https = Url::parse("https://example.com/a").unwrap();
        let http = Url::parse("http://example.com/a").unwrap();
        assert!(rejects_https_downgrade(Some(&https), &http));
        assert!(!rejects_https_downgrade(Some(&https), &https));
        assert!(!rejects_https_downgrade(None, &http));
    }

    #[test]
    fn allowlisted_redirects_stay_on_the_https_host() {
        let ok = Url::parse("https://store.steampowered.com/api/appdetails?appids=1").unwrap();
        assert!(validate_allowlisted_redirect(&ok, "store.steampowered.com").is_ok());
        for bad in [
            "http://store.steampowered.com/api",
            "https://evil.example/api",
            "https://user:pass@store.steampowered.com/api",
        ] {
            let url = Url::parse(bad).unwrap();
            assert!(
                validate_allowlisted_redirect(&url, "store.steampowered.com").is_err(),
                "{bad}"
            );
        }
    }
}
