// 10 Hz Windows monitor path. VMD follows reference_gui/live_vmd.py (GPL-3.0).
#include "model.hpp"
#include "hil_trace.hpp"
#include "fft_roots.hpp"
#include <new>
#include <numeric>

namespace hrs {
namespace {
const double pi = std::acos(-1.);
struct Section {
    float b0, b1, b2, a1, a2, zi0, zi1;
};
using Filter = std::array<Section, 2>;
// scipy.signal.butter(2, band, fs=10, output="sos") and sosfilt_zi.
const Filter respiration = {
    {{.020083365564211232, .040166731128422464, .020083365564211232, -1.597783176997047,
      .692922413227624, .8242944688568131, -.5650049611387201},
     {1, -2, 1, -1.9207935712581243, .9255748202315399, -.8443778344210071, .8443778344210084}}};
const Filter wide = {
    {{.19061660009749753, .38123320019499507, .19061660009749753, -.42353116456830187,
      .22570986754209776, .7598778440499395, -.02391937499052034},
     {1, -2, 1, -1.9115512375082104, .9156533004832735, -.9504944441474241, .9504944441474252}}};
const Filter cardiac = {
    {{.0790937181169893, .1581874362339786, .0790937181169893, -.6302299016352513, .5515233680826632,
      .26430920830115445, -.11030102047058832},
     {1, -2, 1, -1.364572491198705, .6864972933507617, -.34340292641814374, .34340292641814374}}};


double deviation(const Samples &v, int begin, int end) {
    const float mean = std::accumulate(v.begin()+begin, v.begin()+end, 0.f)/(end-begin);
    float sum = 0;
    for (int i = begin; i < end; ++i) {
        float a = v[i]-mean;
        sum += a*a;
    }
    return std::sqrt(sum/(end-begin));
}

void filter_phase(SpectrumWorkspace &work, const Samples &phase, const Filter &filter) {
    constexpr int n = window, pad = 15;
    constexpr float center = (n-1)*.5f, invxx = 12.f/(n*(n*n-1));
    const float mean = std::accumulate(phase.begin(), phase.end(), 0.f)*(1.f/n);
    float xy = 0;
    for (int i = 0; i < n; ++i) {
        float x = i-center;
        xy += x*(phase[i]-mean);
    }
    const float slope = xy*invxx;
    auto first = work.scratch.begin(), last = first + n + 2*pad;
    auto &extended = work.scratch;
    for (int i = 0; i < n; ++i)
        extended[pad + i] = phase[i] - mean - (i-center)*slope;
    for (int i = 1; i <= pad; ++i) {
        extended[pad - i] = 2 * extended[pad] - extended[pad + i];
        extended[pad + n - 1 + i] = 2 * extended[pad + n - 1] - extended[pad + n - 1 - i];
    }
    for (int pass = 0; pass < 2; ++pass) {
        float initial = extended.front();
        for (const auto &s : filter) {
            float z0 = s.zi0 * initial, z1 = s.zi1 * initial;
            for (auto it = first; it != last; ++it) {
                float &x = *it;
                float y = s.b0 * x + z0;
                z0 = s.b1 * x - s.a1 * y + z1;
                z1 = s.b2 * x - s.a2 * y;
                x = y;
            }
        }
        std::reverse(first, last);
    }
    std::copy_n(first + pad, n, work.filtered.begin());
}

template <int N> float sine(int t, const float *quarter) {
    constexpr int q = N/4;
    if (t <= q) return quarter[t];
    if (t <= 2*q) return quarter[2*q - t];
    if (t <= 3*q) return -quarter[t - 2*q];
    return -quarter[N - t];
}
template <int N> Beam root(int i, const float *quarter) {
    return {sine<N>((i + N/4) % N, quarter), -sine<N>(i, quarter)};
}
inline Beam mul(Beam a, Beam b) {
    return {a.real()*b.real() - a.imag()*b.imag(), a.real()*b.imag() + a.imag()*b.real()};
}
void transform800(Beam *out) {
    for (int n : {5,25}) {
        constexpr int radix = 5;
        const int m = n/radix;
        for (int k = 0; k < m; ++k) {
            Beam weight[radix][radix];
            for (int l = 0; l < radix; ++l)
                for (int j = 1; j < radix; ++j)
                    weight[l][j] = root<800>((j * (l*m+k) % n)*(800/n), sin800);
            for (int block = 0; block < 800; block += n) {
                Beam parts[radix];
                for (int j = 0; j < radix; ++j)
                    parts[j] = out[block+j*m+k];
                for (int l = 0; l < radix; ++l) {
                    Beam total = parts[0];
                    for (int j = 1; j < radix; ++j)
                        total += mul(parts[j], weight[l][j]);
                    out[block+l*m+k] = total;
                }
            }
        }
    }
    for (int n : {50,100,200,400,800}) {
        const int m = n/2;
        for (int k = 0; k < m; ++k) {
            const auto w = root<800>(k*(800/n), sin800);
            for (int i = k; i < 800; i += n) {
                const Beam a = out[i], b = mul(out[i+m], w);
                out[i] = a+b;
                out[i+m] = a-b;
            }
        }
    }
}

// All divisors here are positive normal floats. The linear mantissa seed
// comes within 6%; three Newton steps bring it to float32 rounding accuracy.
inline float reciprocal(float x) {
    uint32_t bits;
    std::memcpy(&bits, &x, sizeof(bits));
    bits = 0x7ef311c3u - bits;
    float r;
    std::memcpy(&r, &bits, sizeof(r));
    r *= 2.f-x*r;
    r *= 2.f-x*r;
    return r*(2.f-x*r);
}

void periodogram(SpectrumWorkspace &work, const Samples &signal, bool density,
                 int lo, int hi, float *power) {
    constexpr int n = window-30, fft = 4096, half = fft/2;
    float mean = std::accumulate(signal.begin()+20, signal.end()-10, 0.f)*(1.f/n);
    SpectrumFft::Lease lease(work.fft);
    Beam *out = lease.data();
    std::fill_n(out, half, Beam{});
    auto windowed = [&](int i) -> float {
        if (i >= n) return 0;
        return float((signal[20+i]-mean)*window370[i]);
    };
    for (int i = 0, j = 0; i < (n+1)/2; ++i) {
        const float real = windowed(2*i), imag = windowed(2*i+1);
        // The other seven bit-reversed cells in this initial group are
        // zero. The first three radix-2 stages exactly replicate this cell.
        std::fill_n(out+j, 8, Beam(real, imag));
        for (int bit = half/2; bit; bit /= 2) {
            j ^= bit;
            if (j & bit) break;
        }
    }
    static_assert((n+1)/2 <= half/8, "first three FFT levels must see only one nonzero per group");
    for (int span = 16; span <= half; span *= 2) {
        int m = span/2;
        for (int k = 0; k < m; ++k) {
            auto w = root<fft>(k*(fft/span), sin4096);
            for (int j = k; j < half; j += span) {
                const Beam a = out[j], b = mul(out[j+m], w);
                out[j] = a+b;
                out[j+m] = a-b;
            }
        }
    }
    const float scale = density ? 2.f / (10*n*(3.f/8)) : 2.f / (n*n*.25f);
    for (int i = lo; i <= hi; ++i) {
        const Beam a = out[i], b = std::conj(out[half-i]);
        auto d = a - b;
        auto x = (a + b + mul(Beam(d.imag(), -d.real()), root<fft>(i, sin4096)))*.5f;
        power[i-lo] = std::norm(x)*scale;
    }
}

double vmd_breath(SpectrumWorkspace &work, const Samples &signal) {
    const int n = window, t = 2 * n;
    const float sd = float(deviation(signal, 0, n));
    if (sd < 1e-8)
        return NAN;
    auto &vmd = *work.vmd;
    auto f = vmd.input.data();
    auto &u = vmd.gains;
    auto mirrored = [&](int i) {
        if (i < n/2) return signal[n/2 - 1 - i];
        if (i < n/2 + n) return signal[i - n/2];
        return signal[n - 1 - (i - (t - n/2))];
    };
    const float invsd = 1.f / sd;
    {
        SpectrumFft::Lease lease(work.fft);
        auto fft = lease.data();
        for (int i = 0; i < t; ++i)
            fft[i] = float(mirrored(order800idx[i]) * invsd);
        transform800(fft);
        std::copy_n(fft, n, f);
    }
    // Each modal coefficient stays a real multiple of its input bin:
    // U_k[j] = F[j] * a_k[j]. Keep only a_k during the iterations and
    // use |F|^2 as the fixed per-bin power and convergence weight.
    for (int j = 0; j < n; ++j)
        vmd.power[j] = std::norm(f[j]);
    for (auto &mode : u)
        mode.fill(0.f);
    std::array<float, 3> omega{0, 1.f/6, 1.f/3};
    for (int iteration = 0; iteration < 499; ++iteration) {
        HRS_VMD_ITER();
        float change = 0;
        for (int k = 0; k < 3; ++k) {
            float weighted = 0, power = 0;
            const auto * __restrict left = u[(k+1)%3].data();
            const auto * __restrict right = u[(k+2)%3].data();
            auto * __restrict mode = u[k].data();
            const auto * __restrict power_input = vmd.power.data();
            for (int j = 0; j < n; ++j) {
                const float freq = float(j) * (1.f/t), diff = freq - omega[k];
                const float next = (1.f - (left[j] + right[j])) *
                                   reciprocal(1.f + 1250.f*diff*diff);
                const float delta = next-mode[j], weight = power_input[j];
                change += weight*delta*delta;
                mode[j] = next;
                const float pw = weight*next*next;
                power += pw;
                weighted += freq*pw;
            }
            omega[k] = weighted/std::max(power, 1e-30f);
        }
        if (change/t < 1e-6f)
            break;
    }
    double best = -1;
    auto &selected = work.selected;
    {
    SpectrumFft::Lease lease(work.fft);
    auto fft = lease.data();
    for (int k = 0; k < 3; ++k) {
        const float hz = 10*omega[k];
        if (hz < .1f || hz > .6f)
            continue;
        auto modal_bin = [&](int j) { return f[j]*u[k][j]; };
        auto mirrored_mode = [&](int j) {
            if (j == 0) return modal_bin(0);
            if (j == n) return modal_bin(n-1);
            return j < n ? std::conj(modal_bin(j)) : modal_bin(t-j);
        };
        for (int i = 0; i < t; ++i)
            fft[i] = mirrored_mode(order800idx[i]);
        transform800(fft);
        float mean = 0, variance = 0;
        for (int j = 0; j < n; ++j)
            mean += fft[n/2+j].real()*(1.f/t);
        mean /= n;
        for (int j = 0; j < n; ++j) {
            float d = fft[n/2+j].real()*(1.f/t) - mean;
            variance += d*d;
        }
        double energy = std::sqrt(variance / n);
        if (energy > best) {
            best = energy;
            for (int j = 0; j < n; ++j)
                selected[j] = fft[n/2+j].real()*(1.f/t);
        }
    }
    }
    if (best < .01)
        return NAN;
    constexpr int lo = 41, hi = 245;  // [.1, .6] Hz on the 4096-bin, 10-Hz grid
    auto &power = work.scratch;
    auto end = power.begin() + hi-lo+1;
    periodogram(work, selected, true, lo, hi, power.data());
    auto peak = std::max_element(power.begin(), end);
    const double strength = *peak;
    const int index = lo + int(peak-power.begin());
    auto mid = power.begin()+(hi-lo+1)/2;
    std::nth_element(power.begin(), mid, end);
    if (10*std::log10(std::max(strength/std::max(*mid, 1e-20f), 1e-20)) < 6)
        return NAN;
    return double(index)*10/4096;
}
} // namespace

bool breathing_peak(SpectrumWorkspace &work, const Samples &phase, double &hz, double &strength) {
    filter_phase(work, phase, respiration);
    strength = deviation(work.filtered, 20, window - 10);
    if (strength < .01)
        return false;
    filter_phase(work, phase, wide);
    hz = vmd_breath(work, work.filtered);
    return std::isfinite(hz);
}

bool cardiac_peak(SpectrumWorkspace &work, const Samples &phase, double breath, double &hz, double &strength) {
    filter_phase(work, phase, cardiac);
    if (deviation(work.filtered, 20, window - 10) < .003)
        return false;
    constexpr int lo = 369, hi = 819; // [.9, 2] Hz on the 4096-bin, 10-Hz grid
    auto &power = work.scratch;
    periodogram(work, work.filtered, false, lo-1, hi+1, power.data());
    float maximum = 0;
    int peak = -1;
    std::array<bool, hi-lo+3> harmonic{};
    for (int n = 2; n <= 8; ++n) {
        const double center = n*breath;
        int a = std::max(lo, int(std::floor((center-.05)*(4096./10))));
        int b = std::min(hi, int(std::ceil((center+.05)*(4096./10))));
        for (int i = a; i <= b; ++i)
            harmonic[i-(lo-1)] |= std::abs(double(i)*10/4096-center)<.05;
    }
    for (int i = 1; i <= hi-lo+1; ++i) {
        maximum = std::max(maximum, power[i]);
        if (harmonic[i]) continue;
        if (power[i] > power[i-1] && power[i] > power[i+1] && (peak < 0 || power[i] > power[peak]))
            peak = i;
    }
    if (peak < 0 || power[peak] < std::max(.003f * .003f, .01f * maximum))
        return false;
    double max_peak = power[peak];
    int count = 0;
    for (int i = 1; i <= hi-lo+1; ++i)
        if (!harmonic[i])
            power[count++] = power[i];
    auto mid = power.begin() + count/2;
    std::nth_element(power.begin(), mid, power.begin()+count);
    double median = *mid;
    if (count % 2 == 0) median = (*std::max_element(power.begin(), mid) + *mid)*.5;
    strength = 10 * std::log10(max_peak / std::max(median, 1e-20));
    hz = double(peak + lo - 1) * 10 / 4096;
    return strength >= 8;
}
} // namespace hrs
