"""Example simulation: a small recreational vehicle on an RV-C bus (250 kbit/s), described by rvc.dbc.

Load rvc.dbc as signal database and this script in the Simulation tab; choose the RV-C protocol for the connection to
read the traffic as RV-C. The shared variables steer it:

- 'lights' (0-100): brightness of the three dimmable lights, in percent;
- 'setpoint' (°C): the thermostat's cooling setpoint; the cabin temperature moves towards it while the mode is cool;
- 'pump' (True/False): the water pump draws from the fresh water tank into the grey water tank.

rv_panel.qml (Add panel… in the Simulation tab) sets these variables and shows the tanks, lights, thermostat and
battery as decoded from the bus.

rvc.dbc and the RV-C table come from rvc-spec.yml of rvc-monitor-py (Apache-2.0); see the RV-C section of the
protocols guide.
"""

from can_explorer.scripting import Node, on_start, on_variable

FRESH, BLACK, GREY = 'fresh water', 'black waste', 'gray waste'
TANK_LITRES = {FRESH: 150, BLACK: 80, GREY: 100}
LIGHTS = (1, 2, 3)  # Dimmer instances


class Tanks(Node):
    """TANK_STATUS for fresh, black and grey water every second; the pump moves water from fresh to grey."""

    @on_start
    def start(self):
        self.status = self.message('TANK_STATUS')
        self.levels = {FRESH: 120.0, BLACK: 10.0, GREY: 30.0}  # Litres
        self.every(1.0, self.update)

    def update(self):
        if self.variables.get('pump', False) and self.levels[FRESH] > 0:
            moved = min(0.5, self.levels[FRESH])
            self.levels[FRESH] -= moved
            self.levels[GREY] = min(TANK_LITRES[GREY], self.levels[GREY] + moved)
        for tank, litres in self.levels.items():
            self.status.instance = tank
            self.status.resolution = 100  # Relative level in percent
            self.status.relative_level = round(100 * litres / TANK_LITRES[tank])
            self.status.absolute_level = round(litres)
            self.status.tank_size = TANK_LITRES[tank]
            self.send(self.status)


class Lights(Node):
    """DC_DIMMER_STATUS_3 for three dimmable lights every 500 ms."""

    @on_start
    def start(self):
        self.status = self.message('DC_DIMMER_STATUS_3')
        self.every(0.5, self.update)

    def update(self):
        brightness = max(0.0, min(100.0, float(self.variables.get('lights', 0))))
        for instance in LIGHTS:
            self.status.instance = instance
            self.status.group = 0xFF
            self.status.operating_status_brightness = brightness
            self.status.lock_status = 'load is unlocked'
            self.status.load_status = (
                'operating status is non-zero or flashing' if brightness else 'operating status is zero'
            )
            self.send(self.status)


class Thermostat(Node):
    """THERMOSTAT_STATUS_1 and THERMOSTAT_AMBIENT_STATUS every second; the cabin cools towards the setpoint."""

    @on_start
    def start(self):
        self.status = self.message('THERMOSTAT_STATUS_1')
        self.ambient = self.message('THERMOSTAT_AMBIENT_STATUS')
        self.cabin = 28.0
        self.every(1.0, self.update)

    def update(self):
        setpoint = float(self.variables.get('setpoint', 22.0))
        cooling = self.cabin > setpoint + 0.5
        self.cabin += (setpoint - self.cabin) * 0.05 if cooling else (30.0 - self.cabin) * 0.01
        self.status.instance = 1
        self.status.operating_mode = 'cool'
        self.status.fan_mode = 'auto'
        self.status.fan_speed = 100 if cooling else 0
        self.status.setpoint_temp_cool = setpoint
        self.status.setpoint_temp_heat = 18.0
        self.send(self.status)
        self.ambient.instance = 1
        self.ambient.ambient_temp = round(self.cabin, 2)
        self.send(self.ambient)

    @on_variable('setpoint')
    def changed(self, value):
        self.log('setpoint', value)


class Battery(Node):
    """DC_SOURCE_STATUS_1 of the house battery every 500 ms: the lights draw current from it."""

    @on_start
    def start(self):
        self.status = self.message('DC_SOURCE_STATUS_1')
        self.every(0.5, self.update)

    def update(self):
        load = 2.0 * len(LIGHTS) * float(self.variables.get('lights', 0)) / 100 + (
            3.0 if self.variables.get('pump') else 0
        )
        self.status.instance = 'main house battery bank'
        self.status.device_priority = 'battery soc device'
        self.status.dc_voltage = round(13.2 - 0.02 * load, 2)
        self.status.dc_current = -load  # Discharging
        self.send(self.status)
