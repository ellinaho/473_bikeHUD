"""
receives nav packets from the phone over ble, ran on pi

pi is the ble server here and the phone connects to it. the app writes packets (see nav_packet.py)
to NAV_CHAR_UUID and we just hang on to the newest one in self.nav
"""

import asyncio
import time
from bless import (
    BlessServer,
    BlessGATTCharacteristic,
    GATTCharacteristicProperties,
    GATTAttributePermissions,
)
from nav_packet import NAV_SERVICE_UUID, NAV_CHAR_UUID, NavData, TURN_NAMES, unpack_nav, check_stale, format_imperial

DEVICE_NAME = "BikeHUD"


class NavReceiver:
    def __init__(self):
        self.nav = NavData()    #newest packet from the phone
        self.server = None

    async def start(self):
        """
        - sets up the gatt server with one writable characteristic
        - advertises the service uuid so the phone can find us by uuid (pi name isn't reliable)
        """
        self.server = BlessServer(name=DEVICE_NAME)
        self.server.read_request_func = self.on_read
        self.server.write_request_func = self.on_write

        await self.server.add_new_service(NAV_SERVICE_UUID)
        await self.server.add_new_characteristic(
            NAV_SERVICE_UUID,
            NAV_CHAR_UUID,
            GATTCharacteristicProperties.write | GATTCharacteristicProperties.write_without_response,
            None,
            GATTAttributePermissions.writeable,
        )
        await self.server.start()

    async def stop(self):
        if self.server:
            await self.server.stop()

    def on_write(self, characteristic: BlessGATTCharacteristic, value, **kwargs):
        """
        - bless calls this every time the phone writes
        - junk packets get ignored and we keep the last good one
        """
        characteristic.value = value
        nav = unpack_nav(bytes(value))
        if nav is None:
            return
        nav.last_update = time.monotonic()
        self.nav = nav

    def on_read(self, characteristic: BlessGATTCharacteristic, **kwargs):
        return characteristic.value

    def get_nav(self) -> NavData:
        """
        - newest NavData, valid = false if the phone went quiet
        """
        return check_stale(self.nav)


async def main():
    #quick test: advertise and print whatever comes in
    rx = NavReceiver()
    await rx.start()
    print(f"Advertising as {DEVICE_NAME}, waiting for phone...")
    try:
        while True:
            n = rx.get_nav()
            status = "NAV  " if n.valid else "no nav"
            print(f"{status} {TURN_NAMES.get(n.turn, n.turn):>12}  in {format_imperial(n.dist):>8}  '{n.street}'  "
                  f"remaining {format_imperial(n.remaining)}")
            await asyncio.sleep(1.0)
    finally:
        await rx.stop()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
