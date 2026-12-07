#include "processor.hpp"
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iterator>
#include <iostream>
#include <stdexcept>
#include <string>
#include <memory>
#include <type_traits>

namespace {
using namespace hrs;
uint32_t u32(const uint8_t *p) {
    return uint32_t(p[0]) | uint32_t(p[1]) << 8 | uint32_t(p[2]) << 16 | uint32_t(p[3]) << 24;
}
void rate(double v) {
    if (std::isfinite(v))
        std::cout << v;
}
void replay(std::istream &raw, const Profile &profile, bool wire, bool fall_trace) {
    const uint8_t magic[] = {2, 1, 4, 3, 6, 5, 8, 7};
    SpectrumFft fft;
    SpectrumWorkspace workspace(fft);
    if (!workspace.reserve()) throw std::runtime_error("spectrum memory allocation failed");
    auto words = std::make_unique<uint32_t[]>(HistoryStorage::raw_bytes / sizeof(uint32_t));
    auto blocks = std::make_unique<HistoryStorage::Block[]>(HistoryStorage::blocks);
    HistoryStorage history{words.get(), words.get() + HistoryStorage::iram_words};
    for (unsigned i = 0; i < history.banks; ++i)
        history.bank[i] = blocks.get() + i*history.bank_blocks;
    auto monitor = std::make_unique<Processor>(profile, workspace, history);
    if (fall_trace) std::cout << "frame,presence,fall_event,fall_state,fall_clear_reason,floor_raw_cdb,floor_spread_cdb,"
                                "floor_monitor_empty,floor_shape_bp,floor_excess_bp,floor_hot_cells,"
                                "floor_low_points,floor_below_points,floor_standing\n";
    else if (!wire) std::cout << "frame,heart_mean_bpm,respiration_mean_per_min,presence,fall_event\n"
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
            if (total < 40 || total > Processor::max_packet || u32(&head[32]) > 16) {
                ++begin;
                continue;
            }
            if (pending.end() - head < total)
                break;
            Measurement m{};
            FloorReading floor;
            if (!(fall_trace ? monitor->decode_spatial(&*head, total, m, nullptr, &floor) :
                              monitor->process_packet(&*head, total, m)))
                throw std::runtime_error("invalid TLV in frame " + std::to_string(u32(&head[20])));
            if (fall_trace) {
                std::cout << m.frame << ',' << m.presence << ',' << m.fall << ','
                          << (m.fall_code == fall_latched) << ','
                          << (m.fall_code >= fall_cleared_presence ? m.fall_code - 1 : 0) << ','
                          << floor.raw_cdb << ',' << floor.spread_cdb << ',' << floor.monitor_empty << ','
                          << floor.shape_bp << ',' << floor.excess_bp << ',' << floor.hot_cells << ','
                          << floor.low_points << ',' << floor.below_points << ',' << floor.standing << '\n';
            } else if (wire) {
                std::cout << m.frame << ',' << wire_rate(m.rates.heart) << ','
                          << wire_rate(m.rates.breath) << ',' << m.presence << ',' << m.fall << '\n';
            } else {
                std::cout << m.frame << ',';
                rate(m.rates.heart);
                std::cout << ',';
                rate(m.rates.breath);
                std::cout << ','
                          << (m.presence == 1   ? "present"
                              : m.presence == 0 ? "empty"
                                                : "unknown")
                          << ',' << m.fall << '\n';
            }
            begin += total;
            ++frames;
        }
        pending.erase(pending.begin(), begin);
    }
    if (raw.bad())
        throw std::runtime_error("UART file read error");
    if (!frames)
        throw std::runtime_error("empty UART stream");
    if (wire && !fall_trace)
        std::cerr << "peak_exact_iq_bytes=" << monitor->peak_history_bytes()
                  << " history_overruns=" << monitor->history_overflow_count() << '\n';
    if (monitor->history_overflow_count())
        throw std::runtime_error("waveform history exceeded its fixed budget");
}
} // namespace
#ifdef _WIN32
int wmain(int argc, wchar_t **argv) try {
#else
int main(int argc, char **argv) try {
#endif
    const auto mode = argc == 4 ? std::filesystem::path(argv[3]).string() : "";
    const bool fall_trace = mode == "--fall-state" || mode == "--fall-state-hgp2";
    const bool wire = mode == "--wire" || mode == "--fall-state";
    if (argc != 3 && !wire && !fall_trace) {
        std::cerr << "usage: hrs-gui-parity PROFILE.bin UART.bin [--wire|--fall-state|--fall-state-hgp2]\n";
        return 2;
    }
    std::ifstream profile(std::filesystem::path(argv[1]), std::ios::binary);
    std::ifstream raw(std::filesystem::path(argv[2]), std::ios::binary);
    if (!profile || !raw)
        throw std::runtime_error("cannot open profile or UART");
    const std::vector<uint8_t> profile_bytes{std::istreambuf_iterator<char>(profile), {}};
    Profile install;
    auto load = wire ? load_partition_profile : load_profile;
    if (!load(profile_bytes.data(), profile_bytes.size(), install))
        throw std::runtime_error("invalid HGP2 profile");
    replay(raw, install, wire, fall_trace);
    return std::cout.good() ? 0 : 1;
} catch (const std::exception &e) {
    std::cerr << e.what() << '\n';
    return 1;
}
