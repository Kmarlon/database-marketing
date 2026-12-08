import unittest
from datetime import date
from decimal import Decimal

from src.parsers import (
    is_pseudo_room,
    normalize_cpf,
    parse_check_details,
    parse_folio_postings,
    parse_profile,
    parse_reservation,
)


class TestParsers(unittest.TestCase):
    def test_normalize_cpf_valid_and_invalid(self) -> None:
        self.assertEqual(normalize_cpf("529.982.247-25"), ("52998224725", "529.982.247-25", True))
        self.assertEqual(normalize_cpf("52998224725"), ("52998224725", "529.982.247-25", True))
        self.assertEqual(normalize_cpf("000.000.000-00"), (None, None, False))
        self.assertEqual(normalize_cpf("11111111111"), (None, None, False))
        self.assertEqual(normalize_cpf("12345678900"), (None, None, False))
        self.assertEqual(normalize_cpf(None), (None, None, False))

    def test_parse_reservation_and_packages(self) -> None:
        summary = {
            "reservationIdList": [
                {"type": "Reservation", "id": "102030"},
                {"type": "Confirmation", "id": "CNF9988"},
            ],
            "reservationStatus": "Checked Out",
            "createDateTime": "2026-10-01T12:00:00Z",
            "lastModifyDateTime": "2026-10-15T14:00:00Z",
            "roomStay": {
                "arrivalDate": "2026-10-10",
                "departureDate": "2026-10-14",
                "total": {"amount": 4500.5},
                "ratePlanCode": "BAR",
                "sourceCode": "DIRECT_WEB",
                "guestCounts": {"adults": 2, "children": 1},
            },
            "reservationGuests": [
                {
                    "primary": True,
                    "profileInfo": {"profileIdList": [{"id": "PRF1"}]},
                }
            ],
            "packages": [
                {
                    "packageCode": "KITE01",
                    "description": "Aula Escola de Kite",
                    "amount": 600,
                }
            ],
        }
        parsed = parse_reservation("MAGNA", summary)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["resv_name_id"], 102030)
        self.assertEqual(parsed["numero_reserva"], "CNF9988")
        self.assertEqual(parsed["primary_profile_id"], "PRF1")
        self.assertEqual(parsed["data_checkin"], date(2026, 10, 10))
        self.assertEqual(parsed["data_checkout"], date(2026, 10, 14))
        self.assertEqual(parsed["room_nights"], 4)
        self.assertEqual(parsed["valor_reserva"], Decimal("4500.50"))
        self.assertEqual(parsed["qtd_adultos"], 2)
        self.assertEqual(parsed["qtd_criancas"], 1)
        self.assertEqual(len(parsed["packages"]), 1)
        self.assertEqual(parsed["packages"][0]["package_code"], "KITE01")

    def test_parse_profile(self) -> None:
        payload = {
            "profileDetails": {
                "customer": {
                    "personName": [{"givenName": "Sara", "surname": "Bacelar"}],
                    "gender": "F",
                    "birthDate": "1990-05-15",
                    "taxInfo": {"tax1No": "52998224725"},
                },
                "emails": {
                    "emailInfo": [
                        {"email": {"emailAddress": "SARA@CARMEL.COM.BR", "primaryInd": True}}
                    ]
                },
                "addresses": {
                    "addressInfo": [
                        {
                            "address": {
                                "cityName": "Fortaleza",
                                "state": "CE",
                                "country": {"code": "BR"},
                                "primaryInd": True,
                            }
                        }
                    ]
                },
            }
        }
        parsed = parse_profile("PRF1", payload)
        self.assertTrue(parsed["cpf_valido"])
        self.assertEqual(parsed["cpf_normalizado"], "52998224725")
        self.assertEqual(parsed["nome_completo"], "Sara Bacelar")
        self.assertEqual(parsed["email"], "sara@carmel.com.br")
        self.assertEqual(parsed["sexo"], "Feminino")
        self.assertEqual(parsed["cidade"], "Fortaleza")

    def test_parse_folio_postings(self) -> None:
        payload = {
            "reservationFolioInformation": {
                "folioWindows": [
                    {
                        "folios": [
                            {
                                "postings": [
                                    {
                                        "transactionNo": "9001",
                                        "transactionCode": "4100",
                                        "revenueGroup": "SPA",
                                        "description": "Spa Caudalie Massagem",
                                        "postedAmount": {"amount": 420.0},
                                        "transactionDate": "2026-10-12",
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        }
        postings = parse_folio_postings("MAGNA", 102030, payload)
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0]["posting_key"], "FOLIO:9001")
        self.assertEqual(postings[0]["trx_code"], "4100")
        self.assertEqual(postings[0]["revenue_group"], "SPA")
        self.assertEqual(postings[0]["valor_lancamento"], Decimal("420.00"))

    def test_parse_folio_postings_reservation_folio_windows_and_trx_codes(self) -> None:
        payload = {
            "trxCodesInfo": [
                {
                    "transactionCode": "2000",
                    "description": "Restaurante Principal",
                    "transactionGroup": "FB",
                }
            ],
            "reservationFolioWindows": [
                {
                    "folioWindowNo": 1,
                    "folios": [
                        {
                            "postings": [
                                {
                                    "transactionNo": 77889,
                                    "transactionCode": "2000",
                                    "postingReference": "Mesa 12",
                                    "postedAmount": {"amount": 185.5},
                                    "postingDate": "2026-12-05",
                                }
                            ]
                        }
                    ],
                }
            ],
        }
        postings = parse_folio_postings("TAIBA", 40092167, payload)
        self.assertEqual(len(postings), 1)
        self.assertEqual(postings[0]["posting_key"], "FOLIO:77889")
        self.assertEqual(postings[0]["trx_code"], "2000")
        self.assertEqual(postings[0]["revenue_group"], "FB")
        self.assertEqual(postings[0]["descricao"], "Restaurante Principal - Mesa 12")
        self.assertEqual(postings[0]["valor_lancamento"], Decimal("185.50"))

    def test_is_pseudo_room_detection(self) -> None:
        self.assertTrue(is_pseudo_room({"roomStay": {"roomType": "PM"}}))
        self.assertTrue(is_pseudo_room({"roomStay": {"pseudoRoom": True, "roomType": "STD"}}))
        self.assertTrue(is_pseudo_room({"roomStay": {"roomRates": [{"roomTypeCharged": "pm"}]}}))
        self.assertFalse(is_pseudo_room({"roomStay": {"roomType": "LUXO", "pseudoRoom": False}}))

    def test_parse_check_details_simphony(self) -> None:
        payload = {
            "links": [],
            "checkDetailsInfo": (
                " \n1120 Jose Cleiton                      1 \n"
                "---------------------------------------- \n"
                "CHK 10020927                   TBL 103/2 \n"
                "            11/29/2026 7:21              \n"
                "---------------------------------------- \n"
                " 1 Agua Sem Gas Lata         12.00       \n"
                " 1 Gin  Tonica               55.00       \n"
                " 1 Xicara de Cha              8.00       \n"
            ),
        }
        parsed = parse_check_details("CUMBUCO", "11000332920261201164731", 4001, payload)
        self.assertEqual(parsed["check_date"], date(2026, 11, 29))
        self.assertIn("Gin  Tonica", parsed["check_text"] or "")

    def test_parse_reservation_travel_agent_valor_e_criancas(self) -> None:
        summary = {
            "reservationIdList": [
                {"type": "Reservation", "id": "555001"},
                {"type": "Confirmation", "id": "CNF555"},
            ],
            "reservationStatus": "Reserved",
            "sourceOfSale": {"sourceCode": "CHARME"},
            "attachedProfiles": [
                {"reservationProfileType": "Guest", "name": "Joao Silva"},
                {"reservationProfileType": "TravelAgent", "name": "Reserva Direta - Central"},
            ],
            "roomStay": {
                "arrivalDate": "2026-12-10",
                "departureDate": "2026-12-13",
                "adultCount": 2,
                "childCount": 2,
                "rateAmount": {"amount": 1200.0},
            },
        }
        parsed = parse_reservation("CHARME", summary)
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed["canal_compra"], "Reserva Direta - Central")
        self.assertEqual(parsed["valor_reserva"], Decimal("3600.00"))
        self.assertEqual(parsed["qtd_adultos"], 2)
        self.assertEqual(parsed["qtd_criancas"], 2)

        # Sem TravelAgent e com sourceOfSale=CHARME deve cair em 'Direto', nunca no código do hotel
        summary_direto = {
            "reservationIdList": [{"type": "Reservation", "id": "555002"}],
            "reservationStatus": "Reserved",
            "sourceOfSale": {"sourceCode": "CHARME"},
            "roomStay": {
                "arrivalDate": "2026-12-10",
                "departureDate": "2026-12-12",
                "roomRates": [
                    {
                        "total": {"amountAfterTax": 2450.0},
                        "guestCounts": {"adults": 2, "children": 1},
                    }
                ],
            },
        }
        parsed_direto = parse_reservation("CHARME", summary_direto)
        assert parsed_direto is not None
        self.assertEqual(parsed_direto["canal_compra"], "Direto")
        self.assertEqual(parsed_direto["valor_reserva"], Decimal("2450.00"))
        self.assertEqual(parsed_direto["qtd_adultos"], 2)
        self.assertEqual(parsed_direto["qtd_criancas"], 1)


if __name__ == "__main__":
    unittest.main()
