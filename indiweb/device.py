#!/usr/bin/python

# import os
import logging
import re
from subprocess import check_output


class Device:
    """
    A collection of device related functionalities.
    """

    def __init__(self):
        """
        Initializes the Device class with default host and port.
        """
        self.host = "localhost"
        self.port = 7624

    @staticmethod
    def get_devices(port=None):
        """
        Gets a list of connected INDI devices.

        Args:
            port (int, optional): The port of the INDI server. Defaults to indi_getprop's default.

        Returns:
            list: A list of dictionaries, where each dictionary represents a device
                  with 'device' name and 'connected' status.

        Handles:
            Exception: If there is an error executing the indi_getprop command.
        """
        cmd = ['indi_getprop', '*.CONNECTION.CONNECT']
        if port:
            cmd[1:1] = ['-p', str(port)]
        try:
            output = check_output(cmd).decode('utf_8')
            lines = re.split(r'[\n=]', output)
            output = {lines[i]: lines[i + 1] for i in range(0, len(lines) - 1, 2)}
            # lines = re.split(r'[=]', output)
            devices = []
            for key, val in output.items():
                device_name = re.match("[^.]*", key)
                devices.append({"device": device_name.group(), "connected": val == "On"})
            return devices
        except Exception as e:
            logging.error(e)
            return []
