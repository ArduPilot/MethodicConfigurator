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

### Staged parameter edit

An unsaved addition, deletion, value, change reason, or manual override in the
current configuration step. A step refresh can temporarily hide the edit. Saving
records the resulting parameter rows in that step's file.
