#include "battery_curve.hpp"
#include <cstdio>
#include <cstdlib>

#define CHECK(x) do { if (!(x)) { std::fprintf(stderr,"line %d: %s\n",__LINE__,#x); std::exit(1); } } while(0)

int main() {
    // ADC validity: reject floating, near-zero and saturated pins, accept pack range.
    CHECK(!xmini::battery_raw_valid(0));
    CHECK(!xmini::battery_raw_valid(499));
    CHECK(!xmini::battery_raw_valid(2099));
    CHECK(xmini::battery_raw_valid(2100));
    CHECK(xmini::battery_raw_valid(2926));
    CHECK(xmini::battery_raw_valid(3400));
    CHECK(!xmini::battery_raw_valid(3401));

    // Piecewise linear 0..100% mapping used by the battery manager.
    CHECK(xmini::battery_percent_from_raw(0) == 0);
    CHECK(xmini::battery_percent_from_raw(2449) == 0);
    CHECK(xmini::battery_percent_from_raw(2450) == 0);
    CHECK(xmini::battery_percent_from_raw(2556) == 20);
    CHECK(xmini::battery_percent_from_raw(2662) == 40);
    CHECK(xmini::battery_percent_from_raw(2768) == 60);
    CHECK(xmini::battery_percent_from_raw(2874) == 80);
    CHECK(xmini::battery_percent_from_raw(3080) == 100);
    CHECK(xmini::battery_percent_from_raw(2926) == 85);
    CHECK(xmini::battery_percent_from_raw(4095) == 100);
    std::puts("PASS battery curve");
    return 0;
}
