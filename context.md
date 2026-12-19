## 2026-12-19T12:53:33.008584+00:00

First version. Read-only IPP (Get-Printer-Attributes) monitor. One node per printer. Printers are found by mDNS, by a port-631 scan of the local network and by typed addresses, and each candidate is verified with a real IPP request before a node is added. Written from the IPP standard (RFC 8011 keywords, PWG IPP guide) and one real reply from a Brother HL-L2325DW. ipp_manager.py (settings, discovery, polling) is a hand-added helper next to the node file.

Sources consulted: Internet Printing Protocol (IPP) Registrations, IPP Mail Archive: RE: IPP> MOD> printer-state-reasons [please put this on the IPP W - Printer Working Group, The Printer Working Group How to Use the Internet Printing Protocol, RFC 8011: Internet Printing Protocol/1.1: Model and Semantics - Ian Duncan - Ian Duncan, How to Use the Internet Printing Protocol - Printer Working Group, RFC 8011: Internet Printing Protocol/1.1: Model and Semantics, How to Use the Internet Printing Protocol, RFC 8011: Internet Printing Protocol/1.1: Model and Semantics - Pike Programming Language, - All Implemented Interfaces:

## 2026-12-19T12:56:42.156139+00:00

Fix: typed printer addresses no longer accept a hostname containing spaces. Test fix: multi-value marker attributes are now encoded contiguously in the colour-printer test.

