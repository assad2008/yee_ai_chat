#pragma once

namespace xmini {
// Battery voltage divider on GPIO2 / ADC1_CH2.  The curve matches the
// 12 dB / 12-bit raw readings used by the board's battery manager.
struct BatteryCurvePoint {
    int raw;
    int percent;
};

inline bool battery_raw_valid(int average) {
    // Reject an open/absent divider, a floating pin and a saturated reading.
    // The 0% curve point is raw 2450 (~3.2 V on this divider); raw 2100 is
    // safely below any pack voltage the board can run from.
    return average >= 2100 && average <= 3400;
}

inline int battery_percent_from_raw(int average) {
    static constexpr BatteryCurvePoint kCurve[] = {
        {2450, 0}, {2556, 20}, {2662, 40},
        {2768, 60}, {2874, 80}, {3080, 100},
    };
    constexpr int kPoints = int(sizeof(kCurve) / sizeof(kCurve[0]));
    if (average <= kCurve[0].raw) return 0;
    for (int i = 0; i + 1 < kPoints; ++i) {
        if (average < kCurve[i + 1].raw) {
            const int span = kCurve[i + 1].raw - kCurve[i].raw;
            const int delta = average - kCurve[i].raw;
            return kCurve[i].percent +
                   (delta * (kCurve[i + 1].percent - kCurve[i].percent)) / span;
        }
    }
    return 100;
}
}  // namespace xmini
