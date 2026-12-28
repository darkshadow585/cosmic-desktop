//! Windows.Graphics.Capture. Full screen (the default): one capture item for
//! the chosen monitor. Private mode (opt-in): one item per top-level window of
//! the bound app instance, composited on black; no window means no frame,
//! and a failed window capture means no frame (never a fallback to the
//! monitor). D3D11 staging readback, then JPEG through WIC.
//!
//! Capture sessions stay open between frames, so Windows keeps its yellow
//! capture border around what is being shared for the whole run: the
//! system's own live indicator, next to the client's disclosure line.

use std::collections::HashMap;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, Frame};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo};
use freefall_client_core::protocol::DisplayInfo;
use windows::Graphics::Capture::{Direct3D11CaptureFramePool, GraphicsCaptureItem, GraphicsCaptureSession};
use windows::Graphics::DirectX::Direct3D11::IDirect3DDevice;
use windows::Graphics::DirectX::DirectXPixelFormat;
use windows::Graphics::SizeInt32;
use windows::Win32::Foundation::{HMODULE, LPARAM, RECT};
use windows::Win32::Graphics::Direct3D::D3D_DRIVER_TYPE_HARDWARE;
use windows::Win32::Graphics::Direct3D11::{
    D3D11_CPU_ACCESS_READ, D3D11_CREATE_DEVICE_BGRA_SUPPORT, D3D11_MAP_READ, D3D11_MAPPED_SUBRESOURCE,
    D3D11_SDK_VERSION, D3D11_TEXTURE2D_DESC, D3D11_USAGE_STAGING, D3D11CreateDevice, ID3D11Device, ID3D11DeviceContext,
    ID3D11Multithread, ID3D11Texture2D,
};
use windows::Win32::Graphics::Dxgi::IDXGIDevice;
use windows::Win32::Graphics::Gdi::{EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO};
use windows::Win32::System::RemoteDesktop::ProcessIdToSessionId;
use windows::Win32::System::Threading::GetCurrentProcessId;
use windows::Win32::System::WinRT::Direct3D11::{CreateDirect3D11DeviceFromDXGIDevice, IDirect3DDxgiInterfaceAccess};
use windows::Win32::System::WinRT::Graphics::Capture::IGraphicsCaptureItemInterop;
use windows::Win32::UI::WindowsAndMessaging::MONITORINFOF_PRIMARY;
use windows::core::{BOOL, Interface};

use super::ax::WinPasswordMask;
use super::jpeg::Jpeg;
use super::ocr::SharedFrame;
use super::probe;
use crate::frame::{self, Bgra, Layer};
use crate::winlist;

const FORMAT: DirectXPixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;
const FIRST_FRAME_WAIT: Duration = Duration::from_secs(2);

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("capture: {what}: {e}")
}

struct D3d {
    device: ID3D11Device,
    context: ID3D11DeviceContext,
    winrt: IDirect3DDevice,
}

impl D3d {
    fn new() -> Result<D3d, String> {
        let mut device: Option<ID3D11Device> = None;
        let mut context: Option<ID3D11DeviceContext> = None;
        // SAFETY: out pointers are valid for the call.
        unsafe {
            D3D11CreateDevice(
                None,
                D3D_DRIVER_TYPE_HARDWARE,
                HMODULE::default(),
                D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                None,
                D3D11_SDK_VERSION,
                Some(&mut device),
                None,
                Some(&mut context),
            )
        }
        .map_err(err("D3D11 device"))?;
        let device = device.ok_or("capture: no D3D11 device")?;
        let context = context.ok_or("capture: no D3D11 context")?;
        // The frame pools are free-threaded: Windows uses this device from its
        // capture thread while ours copies and maps on the immediate context.
        // The immediate context is not thread-safe on its own.
        let guard: ID3D11Multithread = context.cast().map_err(err("D3D11 multithread"))?;
        // SAFETY: a valid context; the call only sets a flag.
        let _ = unsafe { guard.SetMultithreadProtected(true) };
        let dxgi: IDXGIDevice = device.cast().map_err(err("DXGI device"))?;
        // SAFETY: a valid DXGI device.
        let winrt: IDirect3DDevice = unsafe { CreateDirect3D11DeviceFromDXGIDevice(&dxgi) }
            .and_then(|i| i.cast())
            .map_err(err("WinRT device"))?;
        Ok(D3d { device, context, winrt })
    }

    fn read_cached(
        &self,
        texture: &ID3D11Texture2D,
        size: SizeInt32,
        cache: &mut Option<(ID3D11Texture2D, u32, u32, u32)>,
    ) -> Result<Bgra, String> {
        let mut desc = D3D11_TEXTURE2D_DESC::default();
        // SAFETY: valid out pointer; the cached staging texture is reused
        // across frames of the same size/format and mapped only on this thread.
        unsafe {
            texture.GetDesc(&mut desc);
            let need_new = match cache.as_ref() {
                Some((_, cw, ch, cf)) => *cw != desc.Width || *ch != desc.Height || *cf != desc.Format.0 as u32,
                None => true,
            };
            if need_new {
                let mut sdesc = desc;
                sdesc.Usage = D3D11_USAGE_STAGING;
                sdesc.BindFlags = 0;
                sdesc.CPUAccessFlags = D3D11_CPU_ACCESS_READ.0 as u32;
                sdesc.MiscFlags = 0;
                let mut staging: Option<ID3D11Texture2D> = None;
                self.device
                    .CreateTexture2D(&sdesc, None, Some(&mut staging))
                    .map_err(err("staging texture"))?;
                let staging = staging.ok_or("capture: no staging texture")?;
                *cache = Some((staging, desc.Width, desc.Height, desc.Format.0 as u32));
            }
            let staging = &cache.as_ref().unwrap().0;
            self.context.CopyResource(staging, texture);
            let mut mapped = D3D11_MAPPED_SUBRESOURCE::default();
            self.context
                .Map(staging, 0, D3D11_MAP_READ, 0, Some(&mut mapped))
                .map_err(err("map"))?;
            let w = (size.Width.max(1) as u32).min(desc.Width);
            let h = (size.Height.max(1) as u32).min(desc.Height);
            let pitch = mapped.RowPitch as usize;
            let row = w as usize * 4;
            // D3D11 guarantees `pitch` bytes per row except the last, which
            // may end right after its pixels: never claim more than that.
            let img = if mapped.pData.is_null() || h == 0 || row == 0 || pitch < row {
                Err("capture: short texture readback".into())
            } else {
                let len = pitch * (h as usize - 1) + row;
                let bytes = std::slice::from_raw_parts(mapped.pData as *const u8, len);
                Bgra::from_rows(w, h, pitch, bytes)
            };
            self.context.Unmap(staging, 0);
            img
        }
    }
}

/// One open capture: an item (monitor or window), its frame pool and session,
/// a reusable D3D11 staging texture, and the last frame (Windows only sends a
/// frame when something changed).
struct Stream {
    pool: Direct3D11CaptureFramePool,
    session: GraphicsCaptureSession,
    size: SizeInt32,
    staging: Option<(ID3D11Texture2D, u32, u32, u32)>,
    last: Option<Bgra>,
}

impl Stream {
    fn open(d3d: &D3d, item: GraphicsCaptureItem) -> Result<Stream, String> {
        let size = item.Size().map_err(err("item size"))?;
        let pool =
            Direct3D11CaptureFramePool::CreateFreeThreaded(&d3d.winrt, FORMAT, 2, size).map_err(err("frame pool"))?;
        let session = pool.CreateCaptureSession(&item).map_err(err("session"))?;
        session.StartCapture().map_err(err("start"))?;
        Ok(Stream {
            pool,
            session,
            size,
            staging: None,
            last: None,
        })
    }

    /// The newest frame and whether Windows actually delivered a new image.
    /// Waits for the first frame; later, an unchanged screen reuses the
    /// previous one with `updated = false`.
    fn latest(&mut self, d3d: &D3d) -> Result<(&Bgra, bool), String> {
        let deadline = Instant::now()
            + if self.last.is_none() {
                FIRST_FRAME_WAIT
            } else {
                Duration::ZERO
            };
        let mut updated = false;
        loop {
            let mut newest = None;
            while let Ok(f) = self.pool.TryGetNextFrame() {
                if let Some(old) = newest.replace(f) {
                    let _ = old.Close();
                }
            }
            if let Some(f) = newest {
                let content = f.ContentSize().map_err(err("content size"))?;
                if !frame::has_pixels(content.Width, content.Height) {
                    // A minimized or mid-resize window sends an empty frame:
                    // skip it (Recreate would fail with E_INVALIDARG) and keep
                    // the last frame, as for an unchanged screen.
                    let _ = f.Close();
                } else {
                    let surface = f.Surface().map_err(err("surface"))?;
                    let access: IDirect3DDxgiInterfaceAccess = surface.cast().map_err(err("surface access"))?;
                    // SAFETY: the surface wraps a D3D11 texture on our device.
                    let texture: ID3D11Texture2D = unsafe { access.GetInterface() }.map_err(err("texture"))?;
                    let img = d3d.read_cached(&texture, content, &mut self.staging);
                    let _ = f.Close();
                    if content.Width != self.size.Width || content.Height != self.size.Height {
                        // The window or monitor changed size: new buffers for the next frames.
                        self.pool
                            .Recreate(&d3d.winrt, FORMAT, 2, content)
                            .map_err(err("recreate"))?;
                        self.size = content;
                        self.staging = None;
                    }
                    self.last = Some(img?);
                    updated = true;
                }
            }
            if self.last.is_some() || Instant::now() >= deadline {
                break;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        let img = self
            .last
            .as_ref()
            .ok_or_else(|| String::from("capture: Windows.Graphics.Capture sent no frame"))?;
        Ok((img, updated))
    }
}

impl Drop for Stream {
    fn drop(&mut self) {
        let _ = self.session.Close();
        let _ = self.pool.Close();
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
struct Monitor {
    handle: HMONITOR,
    /// `[left, top, right, bottom]`, physical pixels.
    rect: [i32; 4],
}

unsafe extern "system" fn collect_monitor(m: HMONITOR, _: HDC, _: *mut RECT, lparam: LPARAM) -> BOOL {
    // SAFETY: lparam is the &mut Vec<(HMONITOR, bool, RECT)> passed below.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<(HMONITOR, bool, RECT)>) };
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: valid monitor handle from the enumeration and a sized struct.
    if unsafe { GetMonitorInfoW(m, &mut info) }.as_bool() {
        out.push((m, info.dwFlags & MONITORINFOF_PRIMARY != 0, info.rcMonitor));
    }
    BOOL(1)
}

/// Monitors, the primary first: display 1 is the primary monitor.
fn monitors() -> Vec<Monitor> {
    let mut found: Vec<(HMONITOR, bool, RECT)> = Vec::new();
    // SAFETY: the callback only pushes into `found`, which outlives the call.
    let _ = unsafe { EnumDisplayMonitors(None, None, Some(collect_monitor), LPARAM(&mut found as *mut _ as isize)) };
    found.sort_by_key(|(_, primary, r)| (!primary, r.left, r.top));
    found
        .into_iter()
        .map(|(handle, _, r)| Monitor {
            handle,
            rect: [r.left, r.top, r.right, r.bottom],
        })
        .collect()
}

pub struct WinCapture {
    d3d: D3d,
    jpeg: Jpeg,
    masker: WinPasswordMask,
    monitors: Vec<Monitor>,
    /// Open streams: monitors keyed by -(display id), windows by HWND.
    streams: HashMap<isize, Stream>,
    /// Private mode: the bound app instance. None: full screen only.
    target: Option<TargetBinding>,
    max_edge: u32,
    prev_frame: Option<Bgra>,
    prev_cv: Option<crate::cv_watch::LumaFrame>,
    scratch: frame::FrameScratch,
    last_changed: Option<Vec<i64>>,
    cached_full_key: Option<(u32, [i64; 4], Vec<[i64; 4]>)>,
    cached_full_frame: Option<Frame>,
    cached_priv_key: Option<(TargetBinding, [i64; 4], Vec<[i64; 4]>, Vec<(isize, [i64; 4])>)>,
    cached_priv_frame: Option<Frame>,
    shared_frame: Option<SharedFrame>,
}

impl WinCapture {
    pub fn new(target: Option<TargetBinding>) -> Result<WinCapture, String> {
        Self::with_max_edge_and_frame(target, frame::MAX_EDGE, None)
    }

    pub fn with_max_edge(target: Option<TargetBinding>, max_edge: u32) -> Result<WinCapture, String> {
        Self::with_max_edge_and_frame(target, max_edge, None)
    }

    pub fn with_max_edge_and_frame(
        target: Option<TargetBinding>,
        max_edge: u32,
        shared_frame: Option<SharedFrame>,
    ) -> Result<WinCapture, String> {
        let mut session = 0u32;
        // SAFETY: a plain out-parameter call on this process's own id.
        let session = unsafe { ProcessIdToSessionId(GetCurrentProcessId(), &mut session) }
            .ok()
            .map(|_| session);
        let supported =
            GraphicsCaptureSession::IsSupported().map_err(|e| format!("{} ({:#010x})", e.message(), e.code().0));
        if let Some(why) = frame::capture_unavailable(session, supported) {
            return Err(why);
        }
        let monitors = monitors();
        if monitors.is_empty() {
            return Err("capture: no monitor".into());
        }
        Ok(WinCapture {
            d3d: D3d::new()?,
            jpeg: Jpeg::new()?,
            masker: WinPasswordMask::new()?,
            monitors,
            streams: HashMap::new(),
            target,
            max_edge: max_edge.max(320),
            prev_frame: None,
            prev_cv: None,
            scratch: frame::FrameScratch::default(),
            last_changed: None,
            cached_full_key: None,
            cached_full_frame: None,
            cached_priv_key: None,
            cached_priv_frame: None,
            shared_frame,
        })
    }

    fn interop() -> Result<IGraphicsCaptureItemInterop, String> {
        windows::core::factory::<GraphicsCaptureItem, IGraphicsCaptureItemInterop>().map_err(err("interop"))
    }

    /// Re-enumerate monitors and drop streams whose layout moved (#748).
    /// The session calls this at the top of every capture cycle, so
    /// bounds, the display list and the frame crop can never disagree
    /// with live window/input coordinates. Cheap (EnumDisplayMonitors
    /// only); a failed enumeration keeps the last known layout.
    fn refresh_layout(&mut self) {
        let fresh = monitors();
        if fresh.is_empty() {
            return;
        }
        let old_pairs: Vec<(isize, [i32; 4])> = self.monitors.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
        let new_pairs: Vec<(isize, [i32; 4])> = fresh.iter().map(|m| (m.handle.0 as isize, m.rect)).collect();
        for key in winlist::stale_monitor_keys(&old_pairs, &new_pairs) {
            self.streams.remove(&key);
        }
        self.monitors = fresh;
    }

    fn monitor_stream(&mut self, display: u32) -> Result<(isize, [i32; 4], bool), String> {
        self.refresh_layout();
        let m = *self
            .monitors
            .get(display.wrapping_sub(1) as usize)
            .ok_or("capture: unknown display")?;
        let key = -(display as isize);
        if !self.streams.contains_key(&key) {
            // SAFETY: a monitor handle from EnumDisplayMonitors.
            let item: GraphicsCaptureItem =
                unsafe { Self::interop()?.CreateForMonitor(m.handle) }.map_err(err("monitor item"))?;
            self.streams.insert(key, Stream::open(&self.d3d, item)?);
        }
        let d3d = &self.d3d;
        let (_, updated) = self.streams.get_mut(&key).unwrap().latest(d3d)?;
        Ok((key, m.rect, updated))
    }

    fn window_image(&mut self, hwnd: isize) -> Result<(&Bgra, bool), String> {
        if !self.streams.contains_key(&hwnd) {
            // SAFETY: a top-level window handle of the bound target, checked by the caller.
            let item: GraphicsCaptureItem =
                unsafe { Self::interop()?.CreateForWindow(probe::hwnd(hwnd)) }.map_err(err("window item"))?;
            self.streams.insert(hwnd, Stream::open(&self.d3d, item)?);
        }
        let d3d = &self.d3d;
        self.streams.get_mut(&hwnd).unwrap().latest(d3d)
    }

    fn encode(
        &mut self,
        img: Bgra,
        owner: Option<TargetBinding>,
        region_origin: [f64; 2],
        secret_rects: &[[f64; 4]],
    ) -> Result<Frame, String> {
        let raw_w = img.width;
        let raw_h = img.height;
        let img = frame::fit_into(img, self.max_edge, &mut self.scratch);
        if let Some(shared) = &self.shared_frame {
            let sx = img.width as f64 / raw_w.max(1) as f64;
            let sy = img.height as f64 / raw_h.max(1) as f64;
            let frame_secrets = secret_rects
                .iter()
                .map(|r| [
                    (r[0] - region_origin[0]) * sx,
                    (r[1] - region_origin[1]) * sy,
                    r[2] * sx,
                    r[3] * sy,
                ])
                .collect();
            if let Ok(mut slot) = shared.lock() {
                *slot = Some((img.clone(), frame_secrets));
            }
        }
        let raw_diff = self.prev_frame.as_ref().and_then(|prev| frame::diff_rect(prev, &img));
        let cv_now = crate::cv_watch::LumaFrame::from_bgra(&img);
        self.last_changed = self.prev_frame.as_ref().map(|_| match raw_diff {
            None => Vec::new(),
            Some(r) => {
                if let Some(prev_cv) = &self.prev_cv {
                    let delta = prev_cv.diff(&cv_now);
                    if !delta.is_visual_change() && r[2] < 24 && r[3] < 24 {
                        return Vec::new();
                    }
                }
                r.to_vec()
            }
        });
        self.prev_cv = Some(cv_now);
        let jpeg = self.jpeg.encode_into(&img, &mut self.scratch.bgr24)?;
        let width = img.width;
        let height = img.height;
        // Recycle the previous resized frame buffer back into scratch (zero steady-state alloc!).
        if let Some(old) = self.prev_frame.replace(img) {
            self.scratch.resized = old.data;
        }
        Ok(Frame {
            jpeg,
            width,
            height,
            owner,
        })
    }
}

fn intersect(a: [f64; 4], b: [f64; 4]) -> Option<[f64; 4]> {
    let x1 = a[0].max(b[0]);
    let y1 = a[1].max(b[1]);
    let x2 = (a[0] + a[2]).min(b[0] + b[2]);
    let y2 = (a[1] + a[3]).min(b[1] + b[3]);
    (x2 > x1 && y2 > y1).then_some([x1, y1, x2 - x1, y2 - y1])
}

impl Capture for WinCapture {
    fn refresh(&mut self) {
        self.refresh_layout();
    }

    fn displays(&self) -> Vec<DisplayInfo> {
        // Per-monitor DPI aware: points are physical pixels on Windows.
        self.monitors
            .iter()
            .enumerate()
            .map(|(i, m)| DisplayInfo {
                id: i as u32 + 1,
                width_pt: (m.rect[2] - m.rect[0]) as f64,
                height_pt: (m.rect[3] - m.rect[1]) as f64,
                scale: 1.0,
                origin: [m.rect[0] as f64, m.rect[1] as f64],
            })
            .collect()
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        // Layout is refreshed by the session (refresh()) before this read
        // each capture cycle; never the startup layout (#748).
        let m = self.monitors.get(display.checked_sub(1)? as usize)?;
        Some([
            m.rect[0] as f64,
            m.rect[1] as f64,
            (m.rect[2] - m.rect[0]) as f64,
            (m.rect[3] - m.rect[1]) as f64,
        ])
    }

    fn windows(&self) -> Vec<WindowInfo> {
        probe::windows().into_iter().map(|(_, w)| w).collect()
    }

    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let Some(keep) = &plan.keep else {
            // Full screen: the monitor, cropped to the plan's region.
            let (key, rect, updated) = self.monitor_stream(display)?;
            let rects = self.masker.mask_rects(None);
            let region_q = plan.region.map(|v| v.round() as i64);
            let rects_q: Vec<[i64; 4]> = rects.iter().map(|r| r.map(|v| v.round() as i64)).collect();
            let cache_key = (display, region_q, rects_q);
            if !updated
                && self.cached_full_key.as_ref() == Some(&cache_key)
                && let Some(cached) = &self.cached_full_frame
            {
                self.last_changed = Some(Vec::new());
                return Ok(cached.clone());
            }
            let img = self
                .streams
                .get(&key)
                .and_then(|s| s.last.as_ref())
                .ok_or("capture: Windows.Graphics.Capture sent no frame")?;
            let mut img = frame::crop(img, [rect[0] as f64, rect[1] as f64], plan.region)?;
            frame::mask_rects(&mut img, [plan.region[0], plan.region[1]], &rects);
            let encoded = self.encode(img, None, [plan.region[0], plan.region[1]], &rects)?;
            self.cached_full_key = Some(cache_key);
            self.cached_full_frame = Some(encoded.clone());
            return Ok(encoded);
        };
        // Private mode: only the bound instance's own windows, each from its
        // own capture item. Anything missing fails closed.
        let target = self.target.ok_or("capture: Private mode without a bound target")?;
        let windows = probe::windows();
        let order = winlist::paint_order(&windows, target);
        let mut wanted: Vec<(isize, [f64; 4], [f64; 4])> = Vec::new();
        for (hwnd, rect) in order {
            // The app the window belongs to (a Store app frame: the app, not the frame host).
            let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
                return Err("capture: a window changed owner".into());
            }
            for k in keep {
                if let Some(part) = intersect(rect, *k) {
                    wanted.push((hwnd, rect, part));
                }
            }
        }
        if wanted.is_empty() {
            return Err("capture: no window of the target app on screen".into());
        }
        // Close streams of windows that are gone; the monitor streams stay.
        let live: Vec<isize> = wanted.iter().map(|(h, _, _)| *h).collect();
        self.streams.retain(|k, _| *k < 0 || live.contains(k));
        let mut images: Vec<(Bgra, [f64; 4], [f64; 4])> = Vec::new();
        let mut any_updated = false;
        let mut win_keys: Vec<(isize, [i64; 4])> = Vec::with_capacity(wanted.len());
        for (hwnd, rect, part) in wanted {
            let (img, updated) = self.window_image(hwnd)?;
            let img = img.clone();
            any_updated |= updated;
            // Checked again after the read: a Store frame can be handed to
            // another app between the check above and the capture. Its pixels
            // are dropped, never composited.
            let (pid, _) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid || probe::start_time(pid) != Some(target.start_time) {
                self.streams.remove(&hwnd);
                continue;
            }
            win_keys.push((hwnd, part.map(|v| v.round() as i64)));
            images.push((img, rect, part));
        }
        if images.is_empty() {
            return Err("capture: no window of the target app on screen".into());
        }
        let rects = self.masker.mask_rects(Some(target));
        let region_q = plan.region.map(|v| v.round() as i64);
        let rects_q: Vec<[i64; 4]> = rects.iter().map(|r| r.map(|v| v.round() as i64)).collect();
        let priv_key = (target, region_q, rects_q, win_keys);
        if !any_updated
            && self.cached_priv_key.as_ref() == Some(&priv_key)
            && let Some(cached) = &self.cached_priv_frame
        {
            self.last_changed = Some(Vec::new());
            return Ok(cached.clone());
        }
        let layers: Vec<Layer> = images
            .iter()
            .map(|(image, rect, part)| Layer {
                image,
                origin: [rect[0], rect[1]],
                keep: *part,
            })
            .collect();
        let mut img = frame::composite(plan.region, &layers);
        frame::mask_rects(&mut img, [plan.region[0], plan.region[1]], &rects);
        let encoded = self.encode(img, Some(target), [plan.region[0], plan.region[1]], &rects)?;
        self.cached_priv_key = Some(priv_key);
        self.cached_priv_frame = Some(encoded.clone());
        Ok(encoded)
    }

    fn close_streams(&mut self) {
        self.streams.clear();
        self.prev_frame = None;
        self.prev_cv = None;
        self.last_changed = None;
        self.cached_full_key = None;
        self.cached_full_frame = None;
        self.cached_priv_key = None;
        self.cached_priv_frame = None;
        if let Some(shared) = &self.shared_frame
            && let Ok(mut slot) = shared.lock()
        {
            *slot = None;
        }
    }

    fn last_changed_rect(&self) -> Option<Vec<i64>> {
        self.last_changed.clone()
    }
}
