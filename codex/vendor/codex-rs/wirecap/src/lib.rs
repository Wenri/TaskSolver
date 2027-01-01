//! codex-wirecap — runtime `dlopen` FFI shim onto the shared native bridge
//! (`wirecap/native`, `libwirecap_bridge.so`), which embeds CPython on a worker thread and
//! calls Python `dispatch(kind, stream_id, data)` on the module named by `WIRE_MODULE`.
//!
//! Capture calls sit at the HTTP boundary: the `/v1/responses` request and each streamed
//! `ResponsesStreamEvent` share a [`ResponseCapture`] for exact request correlation.
//!
//! Fully decoupled from libpython/Boost at link time: a plain `codex` run (`WIRE_ENABLE`
//! unset) performs zero `dlopen` calls and carries no Python or Boost runtime dependencies,
//! so the same compiled `codex` binary can serve standalone CLI deployments and TaskSolver.

use std::ffi::CStr;
use std::sync::atomic::AtomicBool;
use std::sync::atomic::AtomicU64;
use std::sync::atomic::Ordering;

static READY: AtomicBool = AtomicBool::new(false);
static TURN: AtomicU64 = AtomicU64::new(0);

#[cfg(unix)]
mod imp {
    use std::ffi::CStr;
    use std::ffi::CString;
    use std::ffi::c_char;
    use std::ffi::c_int;
    use std::ffi::c_void;
    use std::os::unix::ffi::OsStrExt;
    use std::path::Path;
    use std::path::PathBuf;
    use std::sync::Once;
    use std::sync::OnceLock;
    use std::sync::atomic::Ordering;

    use super::READY;

    const RTLD_NOW: c_int = 2;
    #[cfg(target_os = "macos")]
    const RTLD_GLOBAL: c_int = 0x8;
    #[cfg(not(target_os = "macos"))]
    const RTLD_GLOBAL: c_int = 0x100;

    unsafe extern "C" {
        fn dlopen(filename: *const c_char, flags: c_int) -> *mut c_void;
        fn dlsym(handle: *mut c_void, symbol: *const c_char) -> *mut c_void;
        fn dlerror() -> *const c_char;
    }

    struct Bridge {
        ready: unsafe extern "C" fn() -> c_int,
        emit_async: unsafe extern "C" fn(*const c_char, u64, *const u8, usize),
        shutdown: unsafe extern "C" fn(),
    }

    static INIT: Once = Once::new();
    static BRIDGE: OnceLock<Bridge> = OnceLock::new();

    fn bridge_path() -> Option<PathBuf> {
        if let Some(explicit) = std::env::var_os("WIRECAP_BRIDGE_LIB")
            && !explicit.is_empty()
        {
            return Some(PathBuf::from(explicit));
        }
        let exe = std::env::current_exe().ok()?;
        let dir = exe.parent()?;
        let beside = dir.join("libwirecap_bridge.so");
        if beside.is_file() {
            return Some(beside);
        }
        let checkout = dir.join("../../../../../wirecap/native/build/libwirecap_bridge.so");
        if checkout.is_file() {
            return Some(checkout);
        }
        Some(beside)
    }

    unsafe fn last_dlerror() -> String {
        let err = unsafe { dlerror() };
        if err.is_null() {
            "unknown dlopen/dlsym error".to_string()
        } else {
            unsafe { CStr::from_ptr(err) }.to_string_lossy().into_owned()
        }
    }

    unsafe fn load_bridge(path: &Path) -> Result<(Bridge, unsafe extern "C" fn() -> c_int), String> {
        let c_path = CString::new(path.as_os_str().as_bytes())
            .map_err(|_| format!("invalid bridge path: {}", path.display()))?;
        // RTLD_GLOBAL promotes libpython's symbols so stdlib/C-extension modules loaded by
        // the embedded interpreter resolve Py* C-API entry points.
        let handle = unsafe { dlopen(c_path.as_ptr(), RTLD_NOW | RTLD_GLOBAL) };
        if handle.is_null() {
            return Err(format!("{}: {}", path.display(), unsafe { last_dlerror() }));
        }
        unsafe fn sym(handle: *mut c_void, name: &'static CStr) -> Result<*mut c_void, String> {
            let ptr = unsafe { dlsym(handle, name.as_ptr()) };
            if ptr.is_null() {
                Err(format!("{}: {}", name.to_string_lossy(), unsafe { last_dlerror() }))
            } else {
                Ok(ptr)
            }
        }
        let start_ptr = unsafe { sym(handle, c"wire_start")? };
        let ready_ptr = unsafe { sym(handle, c"wire_ready")? };
        let emit_ptr = unsafe { sym(handle, c"wire_emit_async")? };
        let shutdown_ptr = unsafe { sym(handle, c"wire_shutdown")? };
        let wire_start: unsafe extern "C" fn() -> c_int = unsafe { std::mem::transmute(start_ptr) };
        let bridge = Bridge {
            ready: unsafe { std::mem::transmute(ready_ptr) },
            emit_async: unsafe { std::mem::transmute(emit_ptr) },
            shutdown: unsafe { std::mem::transmute(shutdown_ptr) },
        };
        Ok((bridge, wire_start))
    }

    pub fn start() {
        INIT.call_once(|| {
            let Some(path) = bridge_path() else {
                eprintln!("[wirecap] could not determine libwirecap_bridge.so path");
                return;
            };
            match unsafe { load_bridge(&path) } {
                Ok((bridge, wire_start)) => {
                    let rc = unsafe { wire_start() };
                    let _ = BRIDGE.set(bridge);
                    if rc == 0 {
                        READY.store(true, Ordering::Release);
                    }
                }
                Err(err) => {
                    eprintln!("[wirecap] failed to load bridge: {err}");
                }
            }
        });
    }

    pub fn shutdown() {
        if !READY.swap(false, Ordering::AcqRel) {
            return;
        }
        if let Some(bridge) = BRIDGE.get() {
            unsafe { (bridge.shutdown)() };
        }
    }

    pub fn emit(kind: &'static CStr, stream_id: u64, data: &[u8]) {
        if let Some(bridge) = BRIDGE.get() {
            unsafe {
                if (bridge.ready)() == 0 {
                    return;
                }
                (bridge.emit_async)(kind.as_ptr(), stream_id, data.as_ptr(), data.len());
            }
        }
    }
}

/// Start the embedded-CPython bridge once, iff `WIRE_ENABLE` is set. Call at the very top of
/// `main()`, before the tokio runtime — CPython initializes on the bridge's own worker thread.
pub fn start() {
    if std::env::var_os("WIRE_ENABLE").is_none() {
        return;
    }
    #[cfg(unix)]
    imp::start();
}

/// Drain accepted captures and join the bridge worker at the end of `main()`.
pub fn shutdown() {
    if !READY.load(Ordering::Acquire) {
        return;
    }
    #[cfg(unix)]
    imp::shutdown();
}

/// Emit a capture event (ASYNC). Single relaxed load no-op unless [`start`] initialized the bridge.
pub fn emit(kind: &'static CStr, stream_id: u64, data: &[u8]) {
    if !READY.load(Ordering::Relaxed) {
        return;
    }
    #[cfg(unix)]
    imp::emit(kind, stream_id, data);
}

/// Capture one transport request and its response, including cancellation/error cleanup.
pub struct ResponseCapture {
    id: u64,
}

impl ResponseCapture {
    pub fn new(body: &[u8]) -> Self {
        let id = TURN.fetch_add(1, Ordering::Relaxed) + 1;
        emit(c"codex_request", id, body);
        Self { id }
    }

    pub fn event(&self, body: &[u8]) {
        emit(c"codex_event", self.id, body);
    }
}

impl Drop for ResponseCapture {
    fn drop(&mut self) {
        emit(c"codex_end", self.id, &[]);
    }
}
