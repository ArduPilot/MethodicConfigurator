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
calibration results file as the `INS_TCALn_*` or auxiliary `INSn_TCAL_*` parameters, and needs a
**Temperature span** of at least 10 °C.
_Avoid_: tempcal, IMU fit

### Temperature span

The difference between the lowest and highest temperatures used for an IMU's
fit, as recorded to one decimal in the calibration results file. Standard IMU
logs use temperatures after 2 s of smoothing. TCLR logs use the temperature
range shared by the accelerometer and gyroscope.
_Avoid_: temperature range, spread

### Staged parameter edit

An unsaved addition, deletion, value, change reason, or manual override in the
current configuration step. A step refresh can temporarily hide the edit. Saving
records the resulting parameter rows in that step's file.
