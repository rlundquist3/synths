use alloc::boxed::Box;
use core::f32::consts::PI;
use micromath::F32Ext;

use crate::DEFAULT_SAMPLE_RATE;

#[derive(Clone, Copy, Debug)]
pub enum Waveform {
    Sine,
    Sawtooth,
    Square,
    Triangle,
}
pub use self::Waveform::*;

#[derive(Clone, Debug)]
pub struct SamplesByWaveform {
    pub sine: f32,
    pub sawtooth: f32,
    pub square: f32,
    pub triangle: f32,
}

/**
 * TODO: implement lookup table for trig functions if micromath isn't fast enough. try it out for now
 */

#[derive(Clone, Debug)]
pub struct Oscillator {
    sample_rate: u32,
    pub waveform: Waveform,
    pub freq: f32,
    pub phase: f32,
    pub phase_delta: f32,
    last_tri_sample: f32,

    lfo: Option<Box<Oscillator>>,
    lfo_amp: f32,
}

impl Oscillator {
    pub fn new(waveform: Waveform) -> Self {
        Oscillator {
            sample_rate: DEFAULT_SAMPLE_RATE,
            waveform: waveform,
            freq: 0.0,
            phase: 0.0,
            phase_delta: 0.0,
            last_tri_sample: 0.0,

            lfo: Some(Box::new(Oscillator {
                sample_rate: DEFAULT_SAMPLE_RATE,
                waveform,
                freq: 0.0,
                phase: 0.0,
                phase_delta: 0.0,
                last_tri_sample: 0.0,
                lfo: None,
                lfo_amp: 0.0,
            })),
            lfo_amp: 0.0,
        }
    }

    pub fn set_sample_rate(&mut self, sample_rate: u32) {
        self.sample_rate = sample_rate;
        if let Some(lfo) = self.lfo.as_mut() {
            lfo.set_sample_rate(sample_rate);
        }
    }

    pub fn set_waveform(&mut self, waveform: Waveform) {
        self.waveform = waveform;
    }

    pub fn set_freq(&mut self, freq: f32) {
        self.phase_delta = freq * 2.0 * PI / (self.sample_rate as f32);
        self.freq = freq;
    }

    pub fn set_phase(&mut self, mut phase: f32) {
        if phase >= 2.0 * PI {
            phase -= 2.0 * PI;
        }
        self.phase = phase;
    }

    pub fn set_lfo_amp(&mut self, amp: f32) {
        self.lfo_amp = amp;
    }

    pub fn set_lfo_freq(&mut self, freq: f32) {
        if let Some(lfo) = self.lfo.as_mut() {
            lfo.set_freq(freq);
        }
    }

    /// Sets the LFO's phase in radians, e.g. to put several oscillators' LFOs out of phase
    pub fn set_lfo_phase(&mut self, phase: f32) {
        if let Some(lfo) = self.lfo.as_mut() {
            let mut phase = phase % (2.0 * PI);
            if phase < 0.0 {
                phase += 2.0 * PI;
            }
            lfo.set_phase(phase);
        }
    }

    pub fn next_phase(&mut self) -> f32 {
        let mut delta = self.phase_delta;

        if self.lfo_amp > 0.0
            && let Some(lfo) = self.lfo.as_mut()
        {
            if lfo.freq > 0.0 {
                let modulation = self.lfo_amp * lfo.next_sample();
                delta = self.freq * (1.0 + modulation) * 2.0 * PI / (self.sample_rate as f32);
            }
        }

        self.phase += delta;
        if self.phase >= 2.0 * PI {
            self.phase -= 2.0 * PI;
        }

        self.phase
    }

    #[deprecated(note = "use internal LFO instead")]
    pub fn next_phase_with_mod(&mut self, modulation: f32) -> f32 {
        let delta = self.freq * (1.0 + modulation) * 2.0 * PI / (self.sample_rate as f32);
        self.phase += delta;

        if self.phase >= 2.0 * PI {
            self.phase -= 2.0 * PI;
        }

        self.phase
    }

    pub fn next_sample_by_waveform(&mut self) -> SamplesByWaveform {
        self.next_phase();

        let triangle =
            sample_for_phase(Triangle, self.phase, self.phase_delta, self.last_tri_sample);
        self.last_tri_sample = triangle;

        SamplesByWaveform {
            sine: sample_for_phase(Sine, self.phase, self.phase_delta, self.last_tri_sample),
            sawtooth: sample_for_phase(
                Sawtooth,
                self.phase,
                self.phase_delta,
                self.last_tri_sample,
            ),
            square: sample_for_phase(Square, self.phase, self.phase_delta, self.last_tri_sample),
            triangle,
        }
    }

    pub fn next_sample(&mut self) -> f32 {
        self.next_phase();
        let sample = sample_for_phase(
            self.waveform,
            self.phase,
            self.phase_delta,
            self.last_tri_sample,
        );

        match self.waveform {
            Triangle => self.last_tri_sample = sample,
            _ => {}
        }

        sample
    }

    #[deprecated(note = "use internal LFO instead")]
    pub fn next_sample_with_mod(&mut self, modulation: f32) -> f32 {
        self.next_phase_with_mod(modulation);
        let sample = sample_for_phase(
            self.waveform,
            self.phase,
            self.phase_delta,
            self.last_tri_sample,
        );

        match self.waveform {
            Triangle => self.last_tri_sample = sample,
            _ => {}
        }

        sample
    }
}

impl Iterator for Oscillator {
    type Item = f32;

    fn next(&mut self) -> Option<f32> {
        Some(self.next_sample())
    }
}

/// Logic pulled out of next_sample (and used there) for use with FM and other
/// cases where phase may not just be self.phase
pub fn sample_for_phase(
    waveform: Waveform,
    phase: f32,
    phase_delta: f32,
    last_tri_sample: f32,
) -> f32 {
    match waveform {
        Sine => phase.sin(),
        Sawtooth => phase / PI - 1.0 + poly_blep(waveform, phase, phase_delta),
        Square => {
            (match phase < PI {
                true => 1.0,
                false => -1.0,
            }) + poly_blep(waveform, phase, phase_delta)
        }
        Triangle => {
            let base = (match phase < PI {
                true => 1.0,
                false => -1.0,
            }) + poly_blep(waveform, phase, phase_delta);

            phase_delta * base + (1.0 - phase_delta) * last_tri_sample
        }
    }
}

#[inline]
fn poly_blep_offset(t: f32, dt: f32) -> f32 {
    if t < dt {
        let t_norm = t / dt;
        -t_norm * t_norm + 2.0 * t_norm - 1.0
    } else if t > 1.0 - dt {
        let t_norm = (t - 1.0) / dt;
        t_norm * t_norm + 2.0 * t_norm + 1.0
    } else {
        0.0
    }
}

#[inline]
pub fn poly_blep(waveform: Waveform, phase: f32, phase_delta: f32) -> f32 {
    let t = phase / (2.0 * PI);
    let dt = phase_delta / (2.0 * PI);

    match waveform {
        Sawtooth => -1.0 * poly_blep_offset(t, dt),
        Square | Triangle => poly_blep_offset(t, dt) - poly_blep_offset((t + 0.5) % 1.0, dt),
        _ => 0.0,
    }
}
