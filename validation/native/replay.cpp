#include "server_empty.h"
#include <array>
#include <iostream>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

// stdin is a little-endian stream produced by validation/verify.py.
bool readBytes(void *out, size_t size) {
    return bool(std::cin.read(static_cast<char*>(out), size));
}

std::unique_ptr<ServerEmpty> boot() {
    auto sensor = std::make_unique<ServerEmpty>();
    sensor->begin();
    auto site = sensor->vitalGeometry();
    if (pm_config(&site) != 0) throw std::runtime_error("invalid site");
    return sensor;
}

int main() try {
#ifdef _WIN32
    _setmode(_fileno(stdin), _O_BINARY);
#endif
    auto sensor = boot();
    if (sensor->ready() || !sensor->start("00000000000000000000000000000001"))
        throw std::runtime_error("expected an untrained sensor");
    bool evaluating = false;
    std::array<int16_t, 128 * 12 * 2> iq;
    static_assert(sizeof(PMPoint) == 16, "unexpected point layout");
    while (std::cin.peek() != EOF) {
        uint32_t stage, frame, count;
        if (!readBytes(&stage, 4) || !readBytes(&frame, 4) || !readBytes(&count, 4)
            || stage > 1 || count > 512 || !readBytes(iq.data(), sizeof(iq)))
            throw std::runtime_error("invalid replay header or I/Q");
        std::vector<PMPoint> points(count);
        if (count && !readBytes(points.data(), count * sizeof(PMPoint)))
            throw std::runtime_error("incomplete point array");
        if (stage == 0) {
            if (evaluating) throw std::runtime_error("training after test started");
            if (!sensor->ready()) sensor->measure(frame, iq.data(), points.data(), count);
            continue;
        }
        if (!evaluating) {
            if (!sensor->ready()) throw std::runtime_error("training did not finish");
            sensor = boot();
            if (!sensor->ready()) throw std::runtime_error("baseline reload failed");
            evaluating = true;
        }
        auto p = sensor->measure(frame, iq.data(), points.data(), count);
        std::cout << p.frame << ',' << p.heart10 << ',' << p.breath10 << ','
                  << p.presence << ',' << p.fall << '\n';
    }
    if (!evaluating) throw std::runtime_error("no test frames");
    return 0;
} catch (const std::exception &error) {
    std::cerr << error.what() << '\n';
    return 1;
}
