import os, sys, unittest
from unittest.mock import MagicMock, patch
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ipp_printer_node as ipp
R = {'state':1,'printing':False,'text':'','low_toner':False,'low_paper':False,'door_open':False,'jam':False,
     'err':0,'paper':0,'levels':{'K':53,'C':59},'jobs':0,'accepting':True}
class T(unittest.TestCase):
    def test_force(self):
        now=[20.0]
        with patch.object(ipp.time,'monotonic',lambda: now[0]):
            poly=MagicMock(); poly.db_getNodeDrivers.return_value=[]
            n=ipp.PrinterNode(poly,'ctl','p1','P',MagicMock(),'x')
            def count(f):
                poly.send.reset_mock(); f(); return poly.send.call_count
            def at(t):
                now[0]=20.0+t; return count(lambda: n.apply(R))
            self.assertEqual([at(0),at(30),at(119),at(150),at(418),at(419),at(450)],[15,15,15,0,0,15,0])
            n.set_offline(); self.assertEqual(at(460),15)
            with patch.object(ipp.threading,'Thread'): n.refresh()
            self.assertEqual(at(470),15)
