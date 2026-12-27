# IPP Printers

# IPP Printers

Finds printers on your network that support **IPP (Internet Printing Protocol)** and shows each one as a node on the eisy. It is read-only: it never prints and never changes anything on a printer.

## What you get

A controller with a **Discover** button, and one node per printer showing:

- **Online** (Online / Offline)
- **Printer State**: Idle, Printing, Stopped or Sleeping, with the printer's own alert text shown alongside when it has one
- Yes/No fields: **Printing**, **Low Toner/Ink**, **Low Paper**, **Door Open**, **Paper Jam**
- **Error**: the most serious problem (None, Low Toner/Ink, Out of Toner/Ink, Low Paper, Out of Paper, Door Open, Paper Jam, Offline, Needs Attention, Waste Full)
- **Black / Cyan / Magenta / Yellow Level** (percent). A level the printer does not report shows -1 with the text Unknown, and a color the printer does not have shows -1 with the text Not present.
- **Paper**: OK, Low or Empty
- **Jobs Queued** and **Accepting Jobs**

A **Refresh** button on each printer polls it immediately.

## How printers are found

Three ways, all checked with a real IPP request before a printer is added, so only real printers become nodes:

1. mDNS/Bonjour search (`_ipp._tcp`, `_ipps._tcp`, `_printer._tcp`, `_pdl-datastream._tcp`).
2. A scan of the eisy's own /24 network (or the ranges you set) for devices listening on port 631.
3. Addresses you type in the **printers** setting.

Discovery runs at start, when you press **Discover**, every 10 minutes, and when a printer stops answering. A printer is remembered by its IPP ID, so if its address changes it is found again and its node keeps working. New printers are added automatically unless you set `auto_add` to `no`.

## Settings

See the on-screen help for `printers`, `auto_add`, `scan_network`, `scan_networks` and `ignore`.

## What is and is not tested

- Tested on two printers only: a **Brother HL-L2325DW** (black-and-white laser) at the author's home, and another user with an HP printer. Other brands and color printers are written from the IPP standard and have **not** been tested. Color levels, several supplies and paper levels in particular are unproven on real hardware.
- Support varies by printer. A printer that does not report a value simply shows it as unknown. The Brother, for example, does not report how much paper is in its tray, and it does not report drum life or page count over IPP (the separate Brother Printer plugin reads those another way).
- Printers that only accept encrypted IPP (`ipps`) are supported in the code but untested.
- Whether polling every 30 seconds keeps a printer from sleeping is not known.
- The plugin's own mDNS search has not been confirmed to return results on a real eisy; that is why the network scan and typed addresses exist as well.
- A printer is not removed automatically. If you delete a node and do not want it back, add it to `ignore`.
- The network scan only covers IPv4 networks of up to 1024 addresses each.

## Notes

Printer names are used as node names. If two printers have the same name the second one gets its last address number added.
