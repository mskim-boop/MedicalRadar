#include "processor.hpp"
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <stdexcept>
#include <string>
#include <type_traits>

namespace {
using namespace hrs;
void read(std::istream &s, void *p, size_t n) {
    if (n && !s.read(static_cast<char *>(p), n))
        throw std::runtime_error("truncated input");
}
uint32_t u32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
}
template <class T> void fixed(std::istream &s, T &data) {
    read(s, data.data(), data.size() * sizeof(data[0]));
}
template <class T> std::vector<T> vector_from(std::istream &s, size_t limit) {
    uint32_t n;
    read(s, &n, 4);
    if (n > limit)
        throw std::runtime_error("invalid profile vector length");
    std::vector<T> v(n);
    fixed(s, v);
    return v;
}
Profile load(std::istream &s) {
    char magic[4];
    read(s, magic, 4);
    if (std::memcmp(magic, "HGP1", 4))
        throw std::runtime_error("not an HRS GUI profile");
    uint32_t fields[3];
    read(s, fields, sizeof(fields));
    Profile p;
    p.directions = fields[0];
    p.ceiling = fields[1];
    p.ready = fields[2];
    p.has_empty = true;
    if (p.directions != 508 || fields[1] > 1 || fields[2] != 1)
        throw std::runtime_error("unsupported geometry or incomplete baseline");
    fixed(s, p.bounds);
    fixed(s, p.origin);
    fixed(s, p.rotation);
    fixed(s, p.center);
    fixed(s, p.scale);
    fixed(s, p.motion_max);
    double limits[3];
    read(s, limits, sizeof(limits));
    p.power_empty = limits[0];
    p.power_present = limits[1];
    p.motion_empty = limits[2];
    p.steering.resize(p.directions * antennas);
    fixed(s, p.steering);
    p.baseline.resize(p.directions * bins);
    fixed(s, p.baseline);
    read(s, &p.baseline_median, 4);
    p.floor = vector_from<int32_t>(s, p.baseline.size());
    p.bed = vector_from<int32_t>(s, p.baseline.size());
    p.raised = vector_from<int32_t>(s, p.baseline.size());
    p.raised_xyz.resize(p.raised.size());
    fixed(s, p.raised_xyz);
    for (const auto *group : {&p.floor, &p.bed, &p.raised})
        for (auto i : *group)
            if (i < 0 || size_t(i) >= p.baseline.size())
                throw std::runtime_error("invalid profile cell");
    auto mask = vector_from<MaskKey>(s, 1000000);
    p.masked.insert(mask.begin(), mask.end());
    if (s.peek() != EOF)
        throw std::runtime_error("unexpected profile data");
    return p;
}
void rate(double v) {
    if (std::isfinite(v))
        std::cout << v;
}
void replay(std::istream &raw, const Profile &profile) {
    const uint8_t magic[] = {2, 1, 4, 3, 6, 5, 8, 7};
    Processor monitor(profile);
    std::cout << "frame,heart_mean_bpm,respiration_mean_per_min,presence,fall_event\n"
              << std::setprecision(17);
    size_t frames = 0;
    std::vector<uint8_t> pending;
    std::array<char, 65536> chunk;
    while (raw.read(chunk.data(), chunk.size()) || raw.gcount()) {
        pending.insert(pending.end(), chunk.data(), chunk.data() + raw.gcount());
        auto begin = pending.begin();
        while (pending.end() - begin >= 8) {
            auto head = std::search(begin, pending.end(), std::begin(magic), std::end(magic));
            if (head == pending.end()) {
                begin = pending.end() - 7;
                break;
            }
            begin = head;
            if (pending.end() - head < 40)
                break;
            auto total = u32(&head[12]);
            if (total < 40 || total > 65536 || u32(&head[32]) > 16) {
                ++begin;
                continue;
            }
            if (pending.end() - head < total)
                break;
            Measurement m{};
            if (!monitor.process_packet(&*head, total, m))
                throw std::runtime_error("invalid TLV in frame " + std::to_string(u32(&head[20])));
            std::cout << m.frame << ',';
            rate(m.rates.heart);
            std::cout << ',';
            rate(m.rates.breath);
            std::cout << ','
                      << (m.presence == 1   ? "present"
                          : m.presence == 0 ? "empty"
                                            : "unknown")
                      << ',' << m.fall << '\n';
            begin += total;
            ++frames;
        }
        pending.erase(pending.begin(), begin);
    }
    if (raw.bad())
        throw std::runtime_error("UART file read error");
    if (!frames)
        throw std::runtime_error("empty UART stream");
}
} // namespace
#ifdef _WIN32
int wmain(int argc, wchar_t **argv) try {
#else
int main(int argc, char **argv) try {
#endif
    if (argc != 3) {
        std::cerr << "usage: hrs-gui-parity PROFILE.bin UART.bin\n";
        return 2;
    }
    std::ifstream profile(std::filesystem::path(argv[1]), std::ios::binary);
    std::ifstream raw(std::filesystem::path(argv[2]), std::ios::binary);
    if (!profile || !raw)
        throw std::runtime_error("cannot open profile or UART");
    replay(raw, load(profile));
    return std::cout.good() ? 0 : 1;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
