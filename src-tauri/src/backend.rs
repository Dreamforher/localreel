use std::{
    env,
    io::{self, Read},
    net::{Ipv4Addr, TcpStream},
    os::windows::{
        io::{AsRawHandle, FromRawHandle, OwnedHandle},
        process::{ChildExt, CommandExt},
    },
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Mutex,
    thread::sleep,
    time::{Duration, Instant},
};
use windows_sys::Win32::System::{
    JobObjects::*,
    Threading::{ResumeThread, CREATE_NO_WINDOW, CREATE_SUSPENDED},
};

const HOME: &str = "http://127.0.0.1:8000/";
fn python(dir: &Path) -> PathBuf {
    dir.join(".venv").join("Scripts").join("python.exe")
}
const POLL: Duration = Duration::from_millis(120);

fn root(exe: &Path, configured: Option<PathBuf>) -> Result<PathBuf, String> {
    let dir = configured
        .or_else(|| {
            exe.ancestors()
                .skip(1)
                .find(|p| p.join("run.py").is_file())
                .map(Path::to_owned)
        })
        .ok_or("找不到映库目录，请设置 RASBORA_ROOT 指向项目根目录。")?;
    if !dir.join("run.py").is_file() || !python(&dir).is_file() {
        return Err(format!(
            "请检查 {} 下的 run.py 和 Python 虚拟环境 .venv。",
            dir.display()
        ));
    }
    dir.canonicalize().map_err(|e| e.to_string())
}

fn get(url: &str) -> Option<String> {
    let agent = ureq::Agent::config_builder()
        .proxy(None)
        .max_redirects(0)
        .timeout_global(Some(Duration::from_millis(700)))
        .build()
        .new_agent();
    let mut response = agent.get(url).call().ok()?;
    if response.status() != 200 {
        return None;
    }
    response
        .body_mut()
        .with_config()
        .limit(256 * 1024)
        .read_to_string()
        .ok()
}

fn is_library(html: &str) -> bool {
    html.contains("<title>映库 · 本地影片库</title>") || html.contains("<title>登录映库</title>")
}

fn first_url(body: &str) -> Option<String> {
    let data: serde_json::Value = serde_json::from_str(body).ok()?;
    data["urls"]
        .as_array()?
        .iter()
        .filter_map(|v| v.as_str())
        .find(|url| {
            url.strip_prefix("http://")
                .and_then(|s| s.strip_suffix(":8000"))
                .is_some_and(|s| s.parse::<Ipv4Addr>().is_ok_and(usable))
        })
        .map(str::to_owned)
}

fn usable(ip: Ipv4Addr) -> bool {
    !(ip.is_loopback() || ip.is_link_local() || ip.is_multicast() || ip.is_unspecified())
}

type Interface = (Ipv4Addr, bool, bool);

fn interfaces() -> Vec<Interface> {
    use windows_sys::Win32::{
        Foundation::ERROR_BUFFER_OVERFLOW,
        NetworkManagement::IpHelper::{GetAdaptersAddresses, IP_ADAPTER_ADDRESSES_LH},
        Networking::WinSock::{AF_INET, SOCKADDR_IN},
    };
    let mut size = 16384u32;
    let mut entries = Vec::new();
    for _ in 0..3 {
        // Aligned backing storage owns the entire linked list and its strings.
        let mut buffer = vec![0u64; (size as usize).div_ceil(8)];
        let mut ptr = buffer.as_mut_ptr().cast::<IP_ADAPTER_ADDRESSES_LH>();
        unsafe {
            match GetAdaptersAddresses(AF_INET as u32, 0, std::ptr::null(), ptr, &mut size) {
                ERROR_BUFFER_OVERFLOW => continue,
                0 => (),
                _ => break,
            }
            while let Some(adapter) = ptr.as_ref() {
                ptr = adapter.Next;
                if adapter.OperStatus != 1 {
                    continue;
                }
                let mut desc = String::new();
                if !adapter.Description.is_null() {
                    let mut n = 0;
                    while *adapter.Description.add(n) != 0 {
                        n += 1;
                    }
                    desc = String::from_utf16_lossy(std::slice::from_raw_parts(
                        adapter.Description,
                        n,
                    ))
                    .to_lowercase();
                }
                let physical = matches!(adapter.IfType, 6 | 71)
                    && !["virtual", "vpn", "vmware", "hyper-v", "tap-", "tailscale"]
                        .iter()
                        .any(|word| desc.contains(word));
                let mut addr = adapter.FirstUnicastAddress;
                while let Some(entry) = addr.as_ref() {
                    addr = entry.Next;
                    let socket = &entry.Address;
                    if socket.iSockaddrLength >= std::mem::size_of::<SOCKADDR_IN>() as i32
                        && !socket.lpSockaddr.is_null()
                        && (*socket.lpSockaddr).sa_family == AF_INET
                    {
                        let v4 = &*socket.lpSockaddr.cast::<SOCKADDR_IN>();
                        entries.push((
                            Ipv4Addr::from(v4.sin_addr.S_un.S_addr.to_ne_bytes()),
                            adapter.IfType == 71,
                            physical,
                        ));
                    }
                }
            }
        }
        break;
    }
    entries
}

fn resolve_url(body: Option<&str>, fallback: impl FnOnce() -> Vec<Interface>) -> Option<String> {
    body.and_then(first_url).or_else(|| {
        fallback()
            .into_iter()
            .filter(|(ip, _, _)| usable(*ip))
            .min_by_key(|(ip, wifi, physical)| (!physical, !wifi, !ip.is_private(), *ip))
            .map(|(ip, _, _)| format!("http://{ip}:8000"))
    })
}

pub fn lan_url() -> Option<String> {
    resolve_url(
        get("http://127.0.0.1:8000/api/network/info").as_deref(),
        interfaces,
    )
}

// The Windows venv launcher may spawn another python.exe. Closing this job
// reaps the entire owned tree even if the launcher or a worker is stalled.
fn create_job() -> io::Result<OwnedHandle> {
    unsafe {
        let raw = CreateJobObjectW(std::ptr::null(), std::ptr::null());
        if raw.is_null() {
            return Err(io::Error::last_os_error());
        }
        let handle = OwnedHandle::from_raw_handle(raw);
        let mut limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        if SetInformationJobObject(
            raw,
            JobObjectExtendedLimitInformation,
            (&limits as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
            std::mem::size_of_val(&limits) as u32,
        ) == 0
        {
            return Err(io::Error::last_os_error());
        }
        Ok(handle)
    }
}

fn diagnostics(mut stderr: impl Read) -> String {
    let mut tail = Vec::new();
    let mut block = [0; 1024];
    while let Ok(n) = stderr.read(&mut block) {
        if n == 0 {
            break;
        }
        tail.extend_from_slice(&block[..n]);
        tail.drain(..tail.len().saturating_sub(4096));
    }
    String::from_utf8_lossy(&tail).trim().to_owned()
}

enum Service {
    Idle,
    External,
    Owned(Child, OwnedHandle, std::thread::JoinHandle<String>),
    Stopped,
}

impl Service {
    fn launch(dir: PathBuf, script: &str) -> io::Result<Self> {
        let job = create_job()?;
        let mut child = Command::new(python(&dir))
            .current_dir(dir)
            .arg(script)
            .env("RASBORA_NO_BROWSER", "1")
            .env("RASBORA_DESKTOP_PIPE", "1")
            .env("APP_PORT", "8000")
            .env("PYTHONUTF8", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED)
            .spawn()?;
        if unsafe {
            AssignProcessToJobObject(job.as_raw_handle(), child.as_raw_handle()) == 0
                || ResumeThread(child.main_thread_handle().as_raw_handle()) == u32::MAX
        } {
            let error = io::Error::last_os_error();
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
        let stderr = child.stderr.take().unwrap();
        let reader = std::thread::Builder::new().spawn(move || diagnostics(stderr))?;
        Ok(Self::Owned(child, job, reader))
    }

    fn stop(&mut self) {
        if let Self::Owned(mut child, job, _) = std::mem::replace(self, Self::Stopped) {
            drop(child.stdin.take());
            let deadline = Instant::now() + Duration::from_secs(7);
            while matches!(child.try_wait(), Ok(None)) && Instant::now() < deadline {
                sleep(POLL);
            }
            drop(job);
            let _ = child.wait();
        }
    }
}

pub struct Backend(Mutex<Service>);

impl Default for Backend {
    fn default() -> Self {
        Self(Mutex::new(Service::Idle))
    }
}

impl Backend {
    pub fn stop(&self) {
        self.0.lock().unwrap().stop();
    }

    pub fn start(&self) -> Result<(), String> {
        let deadline = Instant::now() + Duration::from_secs(15);
        {
            let mut state = self.0.lock().unwrap();
            if matches!(*state, Service::Idle) {
                if TcpStream::connect((Ipv4Addr::LOCALHOST, 8000)).is_ok() {
                    *state = Service::External;
                } else {
                    let exe = env::current_exe().map_err(|e| e.to_string())?;
                    let dir = root(&exe, env::var_os("RASBORA_ROOT").map(PathBuf::from))?;
                    *state = Service::launch(dir, "run.py")
                        .map_err(|e| format!("无法启动 Python 服务：{e}"))?;
                }
            }
        }
        self.finish_start(deadline)
    }

    fn finish_start(&self, deadline: Instant) -> Result<(), String> {
        self.wait_ready(deadline).map_err(|mut error| {
            let mut state = self.0.lock().unwrap();
            if !matches!(*state, Service::Stopped) {
                if let Service::Owned(mut child, job, reader) =
                    std::mem::replace(&mut *state, Service::Idle)
                {
                    drop(job);
                    let _ = child.wait();
                    if let Ok(log) = reader.join() {
                        error.push('\n');
                        error.push_str(&log);
                    }
                }
            }
            error
        })
    }

    fn wait_ready(&self, deadline: Instant) -> Result<(), String> {
        while Instant::now() < deadline {
            match &mut *self.0.lock().unwrap() {
                Service::Stopped => return Err("映库正在退出".into()),
                Service::Owned(child, _, _) => {
                    if let Some(status) = child.try_wait().map_err(|e| e.to_string())? {
                        return Err(format!("后端已退出（{status}）。请检查 8000 端口、Python 依赖及 FFmpeg，或运行 start.bat 查看详情。"));
                    }
                }
                _ => {}
            }
            if let Some(html) = get(HOME) {
                if is_library(&html) {
                    return Ok(());
                }
                break;
            }
            sleep(POLL);
        }
        Err(
            "无法连接映库服务，请检查 8000 端口是否被其他程序占用，或运行 start.bat 查看详情。"
                .into(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn locates_repo_and_honors_override() {
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        let exe = repo.join("src-tauri/target/release/app.exe");
        assert_eq!(root(&exe, None).unwrap(), repo.canonicalize().unwrap());
        assert!(root(&exe, Some(exe.clone())).is_err());
        assert!(root(Path::new("app.exe"), Some(repo.into())).is_ok());
    }
    #[test]
    fn extracts_ranked_lan_url() {
        assert_eq!(
            first_url(r#"{"urls":["bad","http://192.168.1.3:8000"]}"#).as_deref(),
            Some("http://192.168.1.3:8000")
        );
        assert_eq!(first_url(r#"{"urls":[]}"#), None);
        assert_eq!(first_url("unauthorized"), None);
    }
    #[test]
    fn unauthorized_uses_physical_wifi_then_private_address() {
        let candidates = || {
            vec![
                (Ipv4Addr::LOCALHOST, true, true),
                (Ipv4Addr::new(169, 254, 1, 1), true, true),
                (Ipv4Addr::new(10, 0, 0, 2), true, false),
                (Ipv4Addr::new(10, 0, 0, 1), false, true),
                (Ipv4Addr::new(8, 8, 8, 8), true, true),
                (Ipv4Addr::new(192, 168, 2, 3), true, true),
            ]
        };
        for body in [
            None,
            Some("401"),
            Some(r#"{"urls":["http://127.0.0.1:8000"]}"#),
        ] {
            assert_eq!(
                resolve_url(body, candidates).as_deref(),
                Some("http://192.168.2.3:8000")
            );
        }
        assert_eq!(resolve_url(None, Vec::new), None);
        assert!(interfaces().iter().all(|(ip, _, _)| !ip.is_multicast()));
    }

    #[test]
    fn remote_permissions_are_minimal() {
        let cap: serde_json::Value =
            serde_json::from_str(include_str!("../capabilities/default.json")).unwrap();
        assert_eq!(cap["local"], false);
        assert_eq!(
            cap["permissions"],
            serde_json::json!([
                "core:event:allow-listen",
                "core:event:allow-unlisten",
                "desktop-controls"
            ])
        );
    }

    #[test]
    fn failed_launch_releases_job_and_can_retry() {
        let host = Backend::default();
        let repo = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
        for timeout in [false, true] {
            let mut service =
                Service::launch(repo.to_owned(), "missing-rasbora-test-script.py").unwrap();
            if !timeout {
                if let Service::Owned(child, ..) = &mut service {
                    child.wait().unwrap();
                }
            }
            *host.0.lock().unwrap() = service;
            let deadline = Instant::now() + Duration::from_secs(if timeout { 0 } else { 2 });
            let error = host.finish_start(deadline).unwrap_err();
            if !timeout {
                assert!(error.contains("missing-rasbora-test-script.py"), "{error}");
            }
            assert!(matches!(*host.0.lock().unwrap(), Service::Idle));
        }
        let log = diagnostics(format!("{}end", "x".repeat(8000)).as_bytes());
        assert_eq!(log.len(), 4096);
        assert!(log.ends_with("end"));
    }

    #[test]
    fn accepts_login_and_library_only() {
        assert!(is_library(include_str!("../../frontend/index.html")));
        assert!(is_library(include_str!("../../frontend/login.html")));
        assert!(!is_library("<title>other</title>"));
    }
    #[test]
    fn stopping_external_is_terminal_and_idempotent() {
        let host = Backend(Mutex::new(Service::External));
        host.stop();
        host.stop();
        assert!(host.start().is_err());
        assert!(matches!(*host.0.lock().unwrap(), Service::Stopped));
    }
}
