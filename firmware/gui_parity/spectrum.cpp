// 10 Hz Windows monitor path. VMD follows reference_gui/live_vmd.py (GPL-3.0).
#include "model.hpp"
#include <numeric>

namespace hrs {
namespace {
const double pi = std::acos(-1.);
struct Section {
    double b0, b1, b2, a1, a2, zi0, zi1;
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

using Samples = std::vector<double>;
using Spectrum = std::vector<Complex>;

double deviation(const Samples &v, int begin, int end) {
    double mean = std::accumulate(v.begin() + begin, v.begin() + end, 0.) / (end - begin), sum = 0;
    for (int i = begin; i < end; ++i) {
        double a = v[i] - mean;
        sum += a * a;
    }
    return std::sqrt(sum / (end - begin));
}

Samples filter_phase(const Samples &phase, const Filter &filter) {
    int n = phase.size();
    const int pad = 15;
    double center = (n - 1) * .5, mean = std::accumulate(phase.begin(), phase.end(), 0.) / n;
    double xx = 0, xy = 0;
    for (int i = 0; i < n; ++i) {
        double x = i - center;
        xx += x * x;
        xy += x * (phase[i] - mean);
    }
    Samples extended(n + 2 * pad);
    for (int i = 0; i < n; ++i)
        extended[pad + i] = phase[i] - mean - (i - center) * xy / xx;
    for (int i = 1; i <= pad; ++i) {
        extended[pad - i] = 2 * extended[pad] - extended[pad + i];
        extended[pad + n - 1 + i] = 2 * extended[pad + n - 1] - extended[pad + n - 1 - i];
    }
    for (int pass = 0; pass < 2; ++pass) {
        double initial = extended.front();
        for (const auto &s : filter) {
            double z0 = s.zi0 * initial, z1 = s.zi1 * initial;
            for (double &x : extended) {
                double y = s.b0 * x + z0;
                z0 = s.b1 * x - s.a1 * y + z1;
                z1 = s.b2 * x - s.a2 * y;
                x = y;
            }
        }
        std::reverse(extended.begin(), extended.end());
    }
    return Samples(extended.begin() + pad, extended.end() - pad);
}

Spectrum roots(int n) {
    Spectrum twiddle(n);
    for (int i = 0; i < n; ++i)
        twiddle[i] = std::polar(1., -2 * pi * i / n);
    return twiddle;
}
// Both transform lengths (800 for VMD, 4096 for the periodogram) factor into 2 and 5.
void transform(const Complex *in, int stride, Complex *out, int n, const Spectrum &twiddle) {
    if (n == 1) {
        out[0] = *in;
        return;
    }
    int radix = n % 2 == 0 ? 2 : 5, m = n / radix, scale = int(twiddle.size()) / n;
    for (int j = 0; j < radix; ++j)
        transform(in + j * stride, radix * stride, out + j * m, m, twiddle);
    for (int k = 0; k < m; ++k) {
        Complex parts[5];
        for (int j = 0; j < radix; ++j)
            parts[j] = out[j * m + k];
        for (int l = 0; l < radix; ++l) {
            int index = l * m + k;
            Complex total = parts[0];
            for (int j = 1; j < radix; ++j)
                total += parts[j] * twiddle[(j * index % n) * scale];
            out[index] = total;
        }
    }
}

Samples periodogram(const Samples &signal, bool density) {
    const int n = signal.size() - 30, fft = 4096;
    double mean = std::accumulate(signal.begin() + 20, signal.end() - 10, 0.) / n, sum = 0, squares = 0;
    Spectrum in(fft), out(fft);
    for (int i = 0; i < n; ++i) {
        double w = .5 - .5 * std::cos(2 * pi * i / n);
        in[i] = (signal[20 + i] - mean) * w;
        sum += w;
        squares += w * w;
    }
    static const auto twiddle = roots(fft);
    transform(in.data(), 1, out.data(), fft, twiddle);
    Samples power(fft / 2 + 1);
    double denom = density ? 10 * squares : sum * sum;
    for (int i = 0; i <= fft / 2; ++i)
        power[i] = std::norm(out[i]) * (i > 0 && i < fft / 2 ? 2. : 1.) / denom;
    return power;
}

double vmd_breath(const Samples &signal) {
    const int n = window, t = 2 * n;
    static const auto twiddle = roots(t);
    double sd = deviation(signal, 0, n);
    if (sd < 1e-8)
        return NAN;
    Spectrum mirror(t), f(t), total(n);
    for (int i = 0; i < n / 2; ++i) {
        mirror[i] = signal[n / 2 - 1 - i] / sd;
        mirror[t - n / 2 + i] = signal[n - 1 - i] / sd;
    }
    for (int i = 0; i < n; ++i)
        mirror[n / 2 + i] = signal[i] / sd;
    transform(mirror.data(), 1, f.data(), t, twiddle);
    std::array<Spectrum, 3> u{Spectrum(n), Spectrum(n), Spectrum(n)};
    std::array<double, 3> omega{0, 1. / 6, 1. / 3};
    for (int iteration = 0; iteration < 499; ++iteration) {
        double change = 0;
        for (int k = 0; k < 3; ++k) {
            double weighted = 0, power = 0;
            for (int j = 0; j < n; ++j) {
                double freq = double(j) / t, diff = freq - omega[k];
                // Gauss-Seidel accumulator, including the previous iteration's last mode.
                total[j] += u[(k + 2) % 3][j] - u[k][j];
                Complex next = (f[j] - total[j]) / (1 + 1250 * diff * diff);
                change += std::norm(next - u[k][j]);
                u[k][j] = next;
                double pw = std::norm(next);
                power += pw;
                weighted += freq * pw;
            }
            omega[k] = weighted / std::max(power, 1e-30);
        }
        if (change / t < 1e-6)
            break;
    }
    double best = -1;
    Samples selected;
    for (int k = 0; k < 3; ++k) {
        double hz = 10 * omega[k];
        if (hz < .1 || hz > .6)
            continue;
        Spectrum input(t), output(t);
        // Inverse via conjugation, with the same endpoint treatment as the GUI.
        input[0] = u[k][0];
        input[n] = u[k][n - 1];
        for (int j = 1; j < n; ++j) {
            input[j] = std::conj(u[k][j]);
            input[t - j] = u[k][j];
        }
        transform(input.data(), 1, output.data(), t, twiddle);
        Samples mode(n);
        for (int j = 0; j < n; ++j)
            mode[j] = output[n / 2 + j].real() / t;
        double energy = deviation(mode, 0, n);
        if (energy > best) {
            best = energy;
            selected = std::move(mode);
        }
    }
    if (best < .01)
        return NAN;
    auto power = periodogram(selected, true);
    int lo = int(std::ceil(.1 * 4096 / 10)), hi = int(std::floor(.6 * 4096 / 10));
    auto peak = std::max_element(power.begin() + lo, power.begin() + hi + 1);
    Samples band(power.begin() + lo, power.begin() + hi + 1);
    if (10 * std::log10(std::max(*peak / std::max(quantile(band, .5), 1e-20), 1e-20)) < 6)
        return NAN;
    return double(peak - power.begin()) * 10 / 4096;
}
} // namespace

bool breathing_peak(const std::vector<double> &phase, double &hz, double &strength) {
    auto filtered = filter_phase(phase, respiration);
    strength = deviation(filtered, 20, int(phase.size()) - 10);
    if (strength < .01)
        return false;
    hz = vmd_breath(filter_phase(phase, wide));
    return std::isfinite(hz);
}

bool cardiac_peak(const std::vector<double> &phase, double breath, double &hz, double &strength) {
    auto filtered = filter_phase(phase, cardiac);
    if (deviation(filtered, 20, int(phase.size()) - 10) < .003)
        return false;
    auto power = periodogram(filtered, false);
    double maximum = 0;
    int peak = -1;
    std::vector<double> eligible;
    for (size_t i = 1; i + 1 < power.size(); ++i) {
        double f = double(i) * 10 / 4096;
        if (f < .9 || f > 2)
            continue;
        maximum = std::max(maximum, power[i]);
        bool harmonic = false;
        for (int n = 2; n <= 8; ++n)
            harmonic |= std::abs(f - n * breath) < .05;
        if (harmonic)
            continue;
        eligible.push_back(power[i]);
        if (power[i] > power[i - 1] && power[i] > power[i + 1] && (peak < 0 || power[i] > power[peak]))
            peak = i;
    }
    if (peak < 0 || power[peak] < std::max(.003 * .003, .01 * maximum))
        return false;
    strength = 10 * std::log10(power[peak] / std::max(quantile(eligible, .5), 1e-20));
    hz = double(peak) * 10 / 4096;
    return strength >= 8;
}
} // namespace hrs
