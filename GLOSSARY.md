# Vehicle configuration

The configuration workflow records the vehicle's hardware and applies parameter
settings in a sequence of configuration steps.

## Language

### Rangefinder

A vehicle component that describes the first ArduPilot rangefinder, whose sensor
type is set by `RNGFND1_TYPE`. Its connection identifies the flight controller
port or connection type and the sensor protocol.

### Configuration step shortcut

A route from one configuration step to a later step that skips part of the
workflow. A shortcut can include an intermediate stop before its final destination.

### IMU temperature calibration

The offline fit, from a binary flight log, of per-IMU polynomials that correct
the accelerometer and gyroscope offsets for temperature. It is written to the
calibration results file as the `INS_TCAL` parameters, and needs a
**Temperature span** of at least 10 °C.
_Avoid_: tempcal, IMU fit

### Temperature span

The difference between the lowest and the highest IMU temperature of a log,
after the 2 s smoothing, as the calibration results file states it with one
decimal in `INS_TCAL1_TMIN` and `INS_TCAL1_TMAX` (and the same for the other
IMUs).
_Avoid_: temperature range, spread
