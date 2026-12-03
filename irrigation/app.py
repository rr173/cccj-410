"""Run the payment simulator, the tanker simulator and the service.

    python3 -m irrigation.app                 # all three, local gateways
    python3 -m irrigation.app --sim-only      # only the payment end
    python3 -m irrigation.app --tanker-only   # only the cross-site tanker end
    python3 -m irrigation.app --service-only  # only the service

The service talks to the payment simulator and the tanker simulator through
HTTP gateways in ``--service-only`` mode, which is the realistic split.  In
the default mode the payment end runs in one process with the service, while
the tanker end is still a real HTTP endpoint on its own port so it can be
restarted independently.
"""

import argparse
import signal
import sys
import threading

from .payment_sim import PaymentSimulator
from .service import HttpGateway, LocalGateway, SettlementService
from .transfer_sim import HttpTransferGateway, LocalTransferGateway
from .web import ServiceServer, SimulatorServer, TransferSimulatorServer


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sim-only", action="store_true")
    parser.add_argument("--tanker-only", action="store_true")
    parser.add_argument("--service-only", action="store_true")
    parser.add_argument("--sim-host", default="127.0.0.1")
    parser.add_argument("--sim-port", type=int, default=8091)
    parser.add_argument("--tanker-host", default="127.0.0.1")
    parser.add_argument("--tanker-port", type=int, default=8092)
    parser.add_argument("--tanker-state", default=None,
                        help="JSON file persisting the tanker simulator so it "
                             "can be restarted independently")
    parser.add_argument("--tanker-url", default=None,
                        help="tanker simulator base URL when running "
                             "--service-only")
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
    tanker_server = None
    if args.tanker_only or (not args.service_only and not args.sim_only):
        tanker_server = TransferSimulatorServer(
            args.tanker_host, args.tanker_port,
            state_path=args.tanker_state).start()
        servers.append(tanker_server)
        print("tanker simulator: %s" % tanker_server.base_url)
    if not args.service_only and not args.tanker_only:
        sim_server = SimulatorServer(args.sim_host, args.sim_port).start()
        servers.append(sim_server)
        print("payment simulator: %s" % sim_server.base_url)
    if not args.sim_only and not args.tanker_only:
        if args.service_only:
            url = args.payment_url or "http://%s:%d" % (args.sim_host, args.sim_port)
            gateway = HttpGateway(url)
            print("payments via: %s" % url)
            tanker_url = args.tanker_url or "http://%s:%d" % (
                args.tanker_host, args.tanker_port)
            transfer_gateway = HttpTransferGateway(tanker_url)
            print("tanker via: %s" % tanker_url)
        else:
            gateway = LocalGateway(sim_server.sim)
            transfer_gateway = LocalTransferGateway(tanker_server.sim)
        service_server = ServiceServer(
            gateway, args.service_host, args.service_port,
            maintenance_state_path=args.maintenance_state,
            dispatch_state_path=args.dispatch_state,
            transfer_gateway=transfer_gateway).start()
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
