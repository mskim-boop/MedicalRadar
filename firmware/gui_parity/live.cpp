// Live host engine for the COM3 Wi-Fi mode: the same Processor the firmware runs,
// fed TI packets over stdin, answering with the firmware's BP2/BV2 line formats.
//
// stdin records: type(1) length(u32 LE) payload
//   'P' TI packet   'G' stream gap: the next frame number decides (a short gap keeps
//       occupancy and vital signs, a long or backwards one resets spatial + vitals)
//   'R' restore fall code (1 byte)   'A' FALL_ACK   'L' fall sensitivity 1-4 (1 byte; answers LEVEL,<n>)
// stdout lines (no CRC; the gateway frames them): BP2,... / BV2,... / ACK,<result> / ERR,<text>
#include "processor.hpp"
#include <cstdio>
#include <fstream>
#include <iterator>
#include <memory>
#include <vector>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

using namespace hrs;

namespace {
bool readAll(void *out, size_t n) { return n == 0 || std::fread(out, 1, n, stdin) == n; }
}

int main(int argc, char **argv) {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
#endif
    if (argc != 2) {
        std::fprintf(stderr, "usage: hrs-wifi-engine PROFILE.hrp2\n");
        return 2;
    }
    std::ifstream file(argv[1], std::ios::binary);
    const std::vector<uint8_t> bytes{std::istreambuf_iterator<char>(file), {}};
    Profile profile;
    if (!file || !load_partition_profile(bytes.data(), bytes.size(), profile)) {
        std::fprintf(stderr, "invalid HRP2 profile\n");
        return 1;
    }
    SpectrumFft fft;
    SpectrumWorkspace workspace(fft);
    if (!workspace.reserve()) return 1;
    auto words = std::make_unique<uint32_t[]>(HistoryStorage::raw_bytes / sizeof(uint32_t));
    auto blocks = std::make_unique<HistoryStorage::Block[]>(HistoryStorage::blocks);
    HistoryStorage history{words.get(), words.get() + HistoryStorage::iram_words};
    for (unsigned i = 0; i < history.banks; ++i) history.bank[i] = blocks.get() + i * history.bank_blocks;
    auto monitor = std::make_unique<Processor>(profile, workspace, history);
    if (!monitor->initialized()) return 1;
    std::printf("READY,%08lx\n", (unsigned long)crc32_ieee(bytes.data(), bytes.size()));
    std::fflush(stdout);

    std::vector<uint8_t> payload(Processor::max_packet);
    for (;;) {
        uint8_t head[5];
        if (!readAll(head, sizeof(head))) return 0;
        const uint32_t n = uint32_t(head[1]) | uint32_t(head[2]) << 8 | uint32_t(head[3]) << 16 | uint32_t(head[4]) << 24;
        if (n > payload.size() || !readAll(payload.data(), n)) return 1;
        switch (head[0]) {
        case 'P': {
            Measurement m{};
            VitalInput input;
            FloorReading floor;
            if (!monitor->decode_spatial(payload.data(), n, m, &input, &floor)) {
                // A damaged packet is one lost frame: the next frame number decides.
                monitor->soft_break();
                std::printf("ERR,RADAR_BAD_FRAME\n");
                break;
            }
            std::printf("BP2,%lu,%d,%d,0,0,%u,%u,%d,%d,%d,%d,%d,%u,%u,%u\n", (unsigned long)m.frame, m.presence, m.fall,
                        unsigned(m.fall_code == fall_latched),
                        m.fall_code >= fall_cleared_presence ? unsigned(m.fall_code - 1) : 0u, int(floor.raw_cdb),
                        int(floor.spread_cdb), int(floor.shape_bp), int(floor.excess_bp), int(floor.hot_cells),
                        unsigned(floor.low_points), unsigned(floor.below_points), unsigned(floor.standing));
            monitor->measure_vitals(m, input);
            std::printf("BV2,%lu,%d,%d,0,0\n", (unsigned long)m.frame, wire_rate(m.rates.heart),
                        wire_rate(m.rates.breath));
            std::printf("FC,%u\n", unsigned(m.fall_code));
            break;
        }
        case 'G':
            monitor->soft_break();
            break;
        case 'R':
            if (n == 1 && payload[0] <= fall_cleared_manual) monitor->restore_fall(payload[0]);
            break;
        case 'L':
            if (n == 1 && payload[0] >= 1 && payload[0] <= 4) {
                monitor->set_fall_level(payload[0]);
                std::printf("LEVEL,%u\n", unsigned(payload[0]));
            } else
                std::printf("ERR,BAD_LEVEL\n");
            break;
        case 'A':
            if (monitor->fall_code() != fall_latched) std::printf("ACK,NOT_LATCHED\n");
            else {
                monitor->restore_fall(fall_cleared_manual);
                std::printf("ACK,CLEARED\n");
            }
            break;
        default:
            std::printf("ERR,UNKNOWN_RECORD\n");
        }
        std::fflush(stdout);
    }
}
