"""Raw ADC codes -> engineering units.

These formulas mirror the firmware exactly (User/user_AdcDataStrategy.c). Two
details are easy to get wrong and are deliberate here:

  * voltage divides by 4095, current by 4096 -- the firmware really does use
    different full-scale constants in the two paths
  * the firmware subtracts a divider error current, voltage_mv/11, expressed in
    units of 10 nA. Leaving it out makes readings disagree with the PC client.
"""

from __future__ import annotations

from dataclasses import dataclass

from .protocol import Sample, RANGE_NAMES

# Shunt resistances, ohms (User/user_AdcDataStrategy.h)
HIGH_CUR_RES = 0.005
MID_CUR_RES = 0.5
LOW_CUR_RES = 50.0

# Precomputed scale factors, uA per LSB
SCALE_LOW = 3.0 / 4096.0 / 50.0 / LOW_CUR_RES * 1_000_000.0
SCALE_MID = 3.0 / 4096.0 / 50.0 / MID_CUR_RES * 1_000_000.0
SCALE_HIGH = 3.0 / 4096.0 / 50.0 / HIGH_CUR_RES * 1_000_000.0

_SCALE_BY_RANGE = {1: SCALE_LOW, 2: SCALE_MID, 3: SCALE_HIGH}


@dataclass
class Calibration:
    """The six floats returned by CMD_CAL_GET, in wire order."""

    low_scale_multiplier: float = 1.0
    low_offset_ua: float = 0.0
    mid_scale_multiplier: float = 1.0
    mid_offset_ua: float = 0.0
    high_scale_multiplier: float = 1.0
    high_offset_ua: float = 0.0

    def as_payload(self) -> tuple[float, ...]:
        return (
            self.low_scale_multiplier,
            self.low_offset_ua,
            self.mid_scale_multiplier,
            self.mid_offset_ua,
            self.high_scale_multiplier,
            self.high_offset_ua,
        )

    @classmethod
    def from_payload(cls, values: list[float]) -> "Calibration":
        if len(values) != 6:
            raise ValueError(f"expected 6 calibration floats, got {len(values)}")
        return cls(*values)

    def multiplier_and_offset(self, rng: int) -> tuple[float, float]:
        if rng == 1:
            return self.low_scale_multiplier, self.low_offset_ua
        if rng == 2:
            return self.mid_scale_multiplier, self.mid_offset_ua
        if rng == 3:
            return self.high_scale_multiplier, self.high_offset_ua
        return 1.0, 0.0


def voltage_mv(vol_adc: int) -> float:
    """Divider is (1000k + 100k) / 100k -> 11x, against a 3.000 V reference."""
    return vol_adc * (3000.0 / 4095.0 * 11.0)


def voltage_v(vol_adc: int) -> float:
    return voltage_mv(vol_adc) / 1000.0


def current_ua(vol_adc: int, cur_adc: int, ref_adc: int, rng: int,
              cal: Calibration) -> float:
    """Current in microamps, including the divider error compensation.

    `vol_adc` feeds the divider error term; the firmware pairs the two inside
    Data_Monitor_Update rather than inside ADC_Convert_Current_uA.
    """
    scale = _SCALE_BY_RANGE.get(rng)
    if scale is None:
        raise ValueError(f"unknown range {rng}")
    multiplier, offset = cal.multiplier_and_offset(rng)

    delta_lsb = float(cur_adc) - float(ref_adc)
    raw_ua = delta_lsb * scale * multiplier + offset

    # firmware keeps 0.01 uA resolution here and subtracts the divider error
    raw_10na = raw_ua * 100.0
    error_10na = voltage_mv(vol_adc) / 11.0
    return (raw_10na - error_10na) / 100.0


@dataclass
class Reading:
    """One converted sample."""

    timestamp: int
    index: int
    range: str
    range_code: int
    voltage_v: float
    current_ua: float
    # raw, so a caller can re-derive with different calibration
    vol_adc: int = 0
    cur_adc: int = 0
    ref_adc: int = 0

    def as_dict(self) -> dict:
        return {
            "timestamp_us": self.timestamp,
            "index": self.index,
            "range": self.range,
            "range_code": self.range_code,
            "voltage_v": round(self.voltage_v, 6),
            "current_ua": round(self.current_ua, 4),
            "current_a": round(self.current_ua * 1e-6, 9),
            "raw": {"vol_adc": self.vol_adc, "cur_adc": self.cur_adc,
                    "ref_adc": self.ref_adc},
        }


def convert_sample(sample: Sample, timestamp: int, index: int,
                   cal: Calibration) -> Reading:
    rng_name = RANGE_NAMES.get(sample.range, f"unknown({sample.range})")
    return Reading(
        timestamp=timestamp,
        index=index,
        range=rng_name,
        range_code=sample.range,
        voltage_v=voltage_v(sample.vol_adc),
        current_ua=current_ua(sample.vol_adc, sample.cur_adc, sample.ref_adc,
                              sample.range, cal),
        vol_adc=sample.vol_adc,
        cur_adc=sample.cur_adc,
        ref_adc=sample.ref_adc,
    )
