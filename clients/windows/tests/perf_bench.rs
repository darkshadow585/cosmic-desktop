//! Release-mode micro-benchmark for Freefall's native Rust frame pipeline.
//! Run with: `cargo test --release -p freefall-windows --test perf_bench -- --ignored --nocapture`

use std::time::Instant;

use freefall_windows::frame::{self, Bgra};

fn synthetic_1080p() -> Bgra {
    let mut img = Bgra::black(1920, 1080);
    for y in 0..1080usize {
        for x in 0..1920usize {
            let i = (y * 1920 + x) * 4;
            img.data[i] = (x.wrapping_mul(3) & 0xFF) as u8;
            img.data[i + 1] = (y.wrapping_mul(5) & 0xFF) as u8;
            img.data[i + 2] = ((x ^ y) & 0xFF) as u8;
            img.data[i + 3] = 255;
        }
    }
    img
}

#[test]
#[ignore = "manual release benchmark"]
fn bench_frame_pipeline() {
    let src = synthetic_1080p();
    let src2 = src.clone();

    let t0 = Instant::now();
    for _ in 0..40 {
        std::hint::black_box(frame::diff_rect(&src, &src2));
    }
    let diff_ms = t0.elapsed().as_secs_f64() * 1000.0 / 40.0;

    let t1 = Instant::now();
    let mut fitted = frame::fit(src.clone(), 1280);
    for _ in 0..20 {
        fitted = frame::fit(src.clone(), 1280);
        std::hint::black_box(&fitted);
    }
    let fit_ms = t1.elapsed().as_secs_f64() * 1000.0 / 20.0;

    let t2 = Instant::now();
    for _ in 0..40 {
        std::hint::black_box(frame::to_bgr24(&fitted));
    }
    let bgr_ms = t2.elapsed().as_secs_f64() * 1000.0 / 40.0;

    let t3 = Instant::now();
    for _ in 0..20 {
        let c = frame::crop(&src, [0.0, 0.0], [0.0, 0.0, 1920.0, 1080.0]).unwrap();
        let f = frame::fit(c, 1280);
        std::hint::black_box(frame::diff_rect(&fitted, &f));
        std::hint::black_box(frame::to_bgr24(&f));
    }
    let full_cpu_ms = t3.elapsed().as_secs_f64() * 1000.0 / 20.0;

    println!(
        "BENCH diff_rect={:.3}ms | fit_1920_to_1280={:.3}ms | to_bgr24_1280x720={:.3}ms | cpu_pipeline_no_jpeg={:.3}ms",
        diff_ms, fit_ms, bgr_ms, full_cpu_ms
    );

    let mut scratch = frame::FrameScratch::default();
    let t_sc_fit = Instant::now();
    let mut prev_sc = frame::fit_into(src.clone(), 1280, &mut scratch);
    for _ in 0..40 {
        let f = frame::fit_into(src.clone(), 1280, &mut scratch);
        scratch.resized = prev_sc.data;
        prev_sc = f;
    }
    let sc_fit_ms = t_sc_fit.elapsed().as_secs_f64() * 1000.0 / 41.0;

    let t_sc_bgr = Instant::now();
    for _ in 0..40 {
        std::hint::black_box(frame::to_bgr24_into(&prev_sc, &mut scratch.bgr24));
    }
    let sc_bgr_ms = t_sc_bgr.elapsed().as_secs_f64() * 1000.0 / 40.0;

    let t_sc_pipe = Instant::now();
    for _ in 0..40 {
        let f = frame::fit_into(src.clone(), 1280, &mut scratch);
        std::hint::black_box(frame::diff_rect(&prev_sc, &f));
        std::hint::black_box(frame::to_bgr24_into(&f, &mut scratch.bgr24));
        scratch.resized = prev_sc.data;
        prev_sc = f;
    }
    let sc_pipe_ms = t_sc_pipe.elapsed().as_secs_f64() * 1000.0 / 40.0;
    println!(
        "SCRATCH fit_into={:.3}ms | to_bgr24_into={:.3}ms | cpu_pipeline_scratch={:.3}ms",
        sc_fit_ms, sc_bgr_ms, sc_pipe_ms
    );

    #[cfg(windows)]
    {
        use freefall_client_core::backend::Capture;
        use freefall_client_core::privacy::CapturePlan;
        use freefall_windows::win::capture::WinCapture;

        let _ = freefall_windows::win::init();
        if let Ok(mut cap) = WinCapture::with_max_edge(None, 1280) {
            let bounds = cap.display_bounds(1).unwrap_or([0.0, 0.0, 1280.0, 720.0]);
            let plan = CapturePlan {
                region: bounds,
                keep: None,
                windows: None,
            };
            // Warm up first WGC frame
            let t_first = Instant::now();
            let first = cap.grab(1, &plan);
            let first_ms = t_first.elapsed().as_secs_f64() * 1000.0;
            if let Ok(f) = first {
                // Measure 25 consecutive grabs (mix of unchanged & changed frames)
                let mut total_ms = 0.0;
                let mut min_ms = f64::INFINITY;
                let mut max_ms = 0.0f64;
                for _ in 0..25 {
                    let t = Instant::now();
                    let _ = cap.grab(1, &plan);
                    let ms = t.elapsed().as_secs_f64() * 1000.0;
                    total_ms += ms;
                    min_ms = min_ms.min(ms);
                    max_ms = max_ms.max(ms);
                }
                println!(
                    "LIVE_WGC first={:.2}ms | avg25={:.2}ms | min={:.2}ms | max={:.2}ms | jpeg_bytes={}",
                    first_ms,
                    total_ms / 25.0,
                    min_ms,
                    max_ms,
                    f.jpeg.len()
                );
            } else {
                println!("LIVE_WGC skipped: {:?}", first.err());
            }
        }
    }
}
