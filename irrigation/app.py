"""Run the payment simulator and the settlement service.

    python3 -m irrigation.app                 # both, local gateway
    python3 -m irrigation.app --sim-only      # only the payment end
    python3 -m irrigation.app --service-only  # only the service

The service talks to the simulator through the HTTP gateway in `--service-only`
mode, which is the realistic split.  In the default `--both` mode the two run in
one process and the simulator is addressed in memory, but it is still exposed
over HTTP so a person (or another tool) can pause, restart and resolve it.
"""

import argparse
import signal
import sys
import threading

from .payment_sim import PaymentSimulator
from .service import HttpGateway, LocalGateway, SettlementService
from .web import ServiceServer, SimulatorServer


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sim-only", action="store_true")
    parser.add_argument("--service-only", action="store_true")
    parser.add_argument("--sim-host", default="127.0.0.1")
    parser.add_argument("--sim-port", type=int, default=8091)
    parser.add_argument("--service-host", default="127.0.0.1")
    parser.add_argument("--service-port", type=int, default=8090)
    parser.add_argument("--payment-url", default=None,
                        help="simulator base URL when running --service-only")
    parser.add_argument("--maintenance-state", default=None,
                        help="JSON file persisting valve/maintenance state so "
                             "the service can resume after a restart")
    parser.add_argument("--dispatch-state", default=None,
                        help="JSON file persisting irrigation shift sessions "
                             "(sheets, deliveries, receipts) so dispatch work "
                             "can resume after a restart")
    args = parser.parse_args(argv)

    stop = threading.Event()

    def on_signal(signum, frame):
        stop.set()

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)

    servers = []
    if not args.service_only:
        sim_server = SimulatorServer(args.sim_host, args.sim_port).start()
        servers.append(sim_server)
        print("payment simulator: %s" % sim_server.base_url)
    if not args.sim_only:
        if args.service_only:
            url = args.payment_url or "http://%s:%d" % (args.sim_host, args.sim_port)
            gateway = HttpGateway(url)
            print("payments via: %s" % url)
        else:
            gateway = LocalGateway(sim_server.sim)
        service_server = ServiceServer(
            gateway, args.service_host, args.service_port,
            maintenance_state_path=args.maintenance_state,
            dispatch_state_path=args.dispatch_state).start()
        servers.append(service_server)
        print("settlement service: %s" % service_server.base_url)

    print("press Ctrl-C to stop")
    while not stop.wait(0.5):
        pass
    for server in servers:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
