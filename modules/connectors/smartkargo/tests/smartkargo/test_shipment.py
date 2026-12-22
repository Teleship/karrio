"""SmartKargo carrier shipment tests."""

import unittest
from unittest.mock import patch, ANY
from .fixture import gateway
import logging
import karrio.sdk as karrio
import karrio.lib as lib
import karrio.core.models as models

logger = logging.getLogger(__name__)


class TestSmartKargoShipment(unittest.TestCase):
    def setUp(self):
        self.maxDiff = None
        self.ShipmentRequest = models.ShipmentRequest(**ShipmentPayload)
        self.ShipmentCancelRequest = models.ShipmentCancelRequest(
            **ShipmentCancelPayload
        )

    def test_create_shipment_request(self):
        request = gateway.mapper.create_shipment_request(self.ShipmentRequest)
        self.assertEqual(lib.to_dict(request.serialize()), ShipmentRequestData)

    def test_return_company_on_each_booking(self):
        payload = models.ShipmentRequest(
            **{
                **ShipmentPayload,
                "parcels": ShipmentPayload["parcels"] * 2,
                "return_address": {
                    "company_name": "Example Returns",
                    "address_line1": "123 Example Road",
                    "address_line2": "Unit 2",
                    "city": "Example City",
                    "state_code": "CA",
                    "postal_code": "90001",
                    "country_code": "US",
                    "phone_number": "+1-555-010-0123",
                    "email": "returns@example.com",
                },
            }
        )
        request = gateway.mapper.create_shipment_request(payload)
        bookings = lib.to_dict(request.serialize())
        self.assertEqual(len(bookings), 2)
        for booking in bookings:
            self.assertListEqual(
                booking["packages"][0]["participants"],
                [
                    *ShipmentRequestData[0]["packages"][0]["participants"],
                    {
                        "type": "ReturnCompany",
                        "name": "Example Returns",
                        "street": "123 Example Road",
                        "street2": "Unit 2",
                        "city": "Example City",
                        "state": "CA",
                        "postCode": "90001",
                        "countryId": "US",
                        "phoneNumber": "+1-555-010-0123",
                        "email": "returns@example.com",
                    },
                ],
            )

    def test_return_company_uses_person_name_and_omits_tax_id(self):
        payload = models.ShipmentRequest(
            **ShipmentPayload,
            return_address={**ReturnAddress, "federal_tax_id": "US000000000"},
        )
        request = gateway.mapper.create_shipment_request(payload)
        participants = lib.to_dict(request.serialize())[0]["packages"][0]["participants"]
        self.assertDictEqual(
            participants[2],
            {
                "type": "ReturnCompany",
                "name": "Jane Doe",
                "street": "123 Example Road",
                "city": "Example City",
                "postCode": "90001",
                "countryId": "US",
            },
        )

    def test_return_company_falls_back_for_foreign_or_incomplete_address(self):
        for field, value in (
            ("country_code", "CA"),
            ("country_code", None),
            ("person_name", None),
            ("postal_code", None),
            ("address_line1", None),
            ("city", " "),
        ):
            with self.subTest(field=field, value=value):
                payload = models.ShipmentRequest(
                    **ShipmentPayload, return_address={**ReturnAddress, field: value}
                )
                request = gateway.mapper.create_shipment_request(payload)
                self.assertEqual(lib.to_dict(request.serialize()), ShipmentRequestData)

    def test_create_shipment(self):
        with patch("karrio.mappers.smartkargo.proxy.lib.request") as mock:
            mock.side_effect = [ShipmentResponse, LabelResponse]
            karrio.Shipment.create(self.ShipmentRequest).from_(gateway)
            self.assertEqual(
                mock.call_args_list[0][1]["url"],
                f"{gateway.settings.server_url}/exchange/single?version=2.0",
            )

    def test_parse_shipment_response(self):
        with patch("karrio.mappers.smartkargo.proxy.lib.request") as mock:
            mock.side_effect = [ShipmentResponse, LabelResponse]
            parsed_response = (
                karrio.Shipment.create(self.ShipmentRequest).from_(gateway).parse()
            )
            self.assertListEqual(
                lib.to_dict(parsed_response),
                ParsedShipmentResponse,
            )

    def _custom_items(self, payload: dict) -> list:
        """The customItems SmartKargo actually receives, after serialization.

        Asserted on the serialized payload rather than the DTO because the
        omit-when-absent behaviour these cases turn on lives in lib.to_dict's
        empty-value filter, not in the mapper: the DTO carries None for every
        absent field either way.
        """
        request = gateway.mapper.create_shipment_request(
            models.ShipmentRequest(**payload)
        )

        return lib.to_dict(request.serialize())[0]["packages"][0]["customItems"]

    def test_create_shipment_request_with_cpsc_exemption(self):
        """A disclaimed line sends the exemption and no certificate identifiers.

        This is the TEL-312 shipment: SmartKargo rejected it because customItems
        reached the carrier with zero CPSC fields.
        """
        self.assertListEqual(
            self._custom_items(
                {**ShipmentPayload, "customs": _cpsc_customs(CpscExemptionMetadata)}
            ),
            [{**CustomItemBase, "cpscShipperExemptionDeclaration": True}],
        )

    def test_create_shipment_request_with_cpsc_certificate(self):
        """A certified line sends the trio and no exemption declaration."""
        self.assertListEqual(
            self._custom_items(
                {**ShipmentPayload, "customs": _cpsc_customs(CpscCertificateMetadata)}
            ),
            [{**CustomItemBase, **CpscCertificateFields}],
        )

    def test_create_shipment_request_with_cpsc_certificate_and_exemption(self):
        """Given both, the certificate wins and the exemption is dropped.

        Filing a real certificate is never less compliant than disclaiming one,
        whereas disclaiming while a certificate exists is the risky direction.
        """
        self.assertListEqual(
            self._custom_items(
                {
                    **ShipmentPayload,
                    "customs": _cpsc_customs(
                        {**CpscCertificateMetadata, **CpscExemptionMetadata}
                    ),
                }
            ),
            [{**CustomItemBase, **CpscCertificateFields}],
        )

    def test_create_shipment_request_with_partial_cpsc_certificate_and_exemption(self):
        """One identifier is enough to drop the exemption.

        The ticket states the precedence rule twice and the two statements disagree
        on partial input. This pins the reading implemented: the trio and the
        exemption are never emitted together, unconditionally.
        """
        self.assertListEqual(
            self._custom_items(
                {
                    **ShipmentPayload,
                    "customs": _cpsc_customs(
                        {
                            "cpsc_certifier_id": "CERT12345678",
                            **CpscExemptionMetadata,
                        }
                    ),
                }
            ),
            [{**CustomItemBase, "cpscCertifierId": "CERT12345678"}],
        )

    def test_create_shipment_request_ignores_non_identifier_cpsc_values(self):
        """A non-identifier must not masquerade as a certificate.

        Metadata is unvalidated JSON, so a client writing `cpscCertifierId ?? 0` sends
        an integer 0, and a GTIN mishandled as a number arrives as a float. Coercing
        either would file a bogus certifier id and - because any identifier suppresses
        the exemption - silently drop the merchant's real declaration, reproducing
        TEL-312 for the only data shape currently in production. A genuine integer
        identifier is still accepted; see the numeric case below.
        """
        for value in [0, 1.5, 12345678901234.0, True, False, [], {}, "", "   "]:
            with self.subTest(certifier_id=value):
                self.assertListEqual(
                    self._custom_items(
                        {
                            **ShipmentPayload,
                            "customs": _cpsc_customs(
                                {
                                    "cpsc_certifier_id": value,
                                    **CpscExemptionMetadata,
                                }
                            ),
                        }
                    ),
                    [{**CustomItemBase, "cpscShipperExemptionDeclaration": True}],
                )

    def test_create_shipment_request_accepts_numeric_cpsc_identifier(self):
        """A numeric GTIN or UPC is a legitimate identifier, not a sentinel."""
        self.assertListEqual(
            self._custom_items(
                {
                    **ShipmentPayload,
                    "customs": _cpsc_customs({"cpsc_product_id": 12345678901234}),
                }
            ),
            [{**CustomItemBase, "cpscProductId": "12345678901234"}],
        )

    def test_create_shipment_request_does_not_truncate_cpsc_identifier(self):
        """An identifier goes out exactly as given, for SmartKargo to judge.

        Truncating to the spec's 19 characters would produce a different,
        well-formed-looking certifier id that SmartKargo accepts - a mis-filed
        certificate is worse than a rejected booking. The fixture is deliberately
        awkward - 56 characters, mixed case, a run of inner spaces, six kinds of
        punctuation - so that any normalization at all fails this test, not only the
        truncation the docstring names, and not only at the bounds the spec happens
        to mention.
        """
        self.assertListEqual(
            self._custom_items(
                {
                    **ShipmentPayload,
                    "customs": _cpsc_customs(
                        {"cpsc_certifier_id": "Cert/1234  5678-9012.3456.7890_abcd+EFGH~ijkl(mnop)qrst."}
                    ),
                }
            ),
            [{**CustomItemBase, "cpscCertifierId": "Cert/1234  5678-9012.3456.7890_abcd+EFGH~ijkl(mnop)qrst."}],
        )

    def test_create_shipment_request_trims_only_surrounding_whitespace(self):
        """Surrounding whitespace is dropped; the value itself is untouched.

        Tabs and newlines count as surrounding whitespace, not only spaces.
        """
        self.assertListEqual(
            self._custom_items(
                {
                    **ShipmentPayload,
                    "customs": _cpsc_customs({"cpsc_certifier_id": " \t CERT12345678 \n "}),
                }
            ),
            [{**CustomItemBase, "cpscCertifierId": "CERT12345678"}],
        )

    def test_create_shipment_request_ignores_non_boolean_cpsc_exemption(self):
        """Only a real boolean true declares an exemption.

        Reading the flag by truthiness would turn the string "false" into a positive
        compliance declaration, and comparing with == would do the same for an integer
        1 - which a shipper storing booleans as 0/1 will send. Losing a declaration
        earns a loud SmartKargo rejection; asserting one that was never made does not.
        """
        for value in ["false", "true", "True", 1, 1.0, 0]:
            with self.subTest(exemption=value):
                self.assertListEqual(
                    self._custom_items(
                        {
                            **ShipmentPayload,
                            "customs": _cpsc_customs(
                                {"cpsc_shipper_exemption_declaration": value}
                            ),
                        }
                    ),
                    [CustomItemBase],
                )

    def test_create_shipment_request_with_fda_code_and_mid(self):
        """An FDA-regulated line sends its product code and manufacturer ID."""
        self.assertListEqual(
            self._custom_items(
                {**ShipmentPayload, "customs": _cpsc_customs(FdaMetadata)}
            ),
            [{**CustomItemBase, **FdaFields}],
        )

    def test_create_shipment_request_with_one_fda_field(self):
        """Each field is independent: either one alone is sent without the other."""
        for metadata, fields in [
            ({"fda_code": "16ABC01"}, {"fdaCode": "16ABC01"}),
            ({"mid": "CNABCMAN123SHA"}, {"mid": "CNABCMAN123SHA"}),
        ]:
            with self.subTest(metadata=metadata):
                self.assertListEqual(
                    self._custom_items(
                        {**ShipmentPayload, "customs": _cpsc_customs(metadata)}
                    ),
                    [{**CustomItemBase, **fields}],
                )

    def test_create_shipment_request_without_fda_metadata(self):
        """A line with no FDA data sends neither field."""
        self.assertListEqual(
            self._custom_items({**ShipmentPayload, "customs": _cpsc_customs({})}),
            [CustomItemBase],
        )

    def test_create_shipment_request_ignores_non_identifier_fda_values(self):
        """Junk values are dropped the same way as CPSC ids (same normalizer)."""
        for value in [0, "  "]:
            with self.subTest(value=value):
                self.assertListEqual(
                    self._custom_items(
                        {
                            **ShipmentPayload,
                            "customs": _cpsc_customs(
                                {"fda_code": value, "mid": value}
                            ),
                        }
                    ),
                    [CustomItemBase],
                )

    def test_create_shipment_request_keeps_fda_values_whole(self):
        """Values over SmartKargo's limits are trimmed, never truncated."""
        self.assertListEqual(
            self._custom_items(
                {
                    **ShipmentPayload,
                    "customs": _cpsc_customs(
                        {"fda_code": " " + "A" * 41 + " ", "mid": "\tCNABCMAN123SHA9012\n"}
                    ),
                }
            ),
            [{**CustomItemBase, "fdaCode": "A" * 41, "mid": "CNABCMAN123SHA9012"}],
        )

    def test_create_shipment_request_with_fda_and_cpsc(self):
        """FDA and CPSC data on one line are both sent; neither suppresses the other."""
        cases = [
            (CpscCertificateMetadata, CpscCertificateFields),
            (CpscExemptionMetadata, {"cpscShipperExemptionDeclaration": True}),
        ]
        for cpsc_metadata, cpsc_fields in cases:
            with self.subTest(cpsc=cpsc_metadata):
                self.assertListEqual(
                    self._custom_items(
                        {
                            **ShipmentPayload,
                            "customs": _cpsc_customs({**cpsc_metadata, **FdaMetadata}),
                        }
                    ),
                    [{**CustomItemBase, **cpsc_fields, **FdaFields}],
                )

    def test_create_shipment_cancel_request(self):
        request = gateway.mapper.create_cancel_shipment_request(
            self.ShipmentCancelRequest
        )
        self.assertEqual(lib.to_dict(request.serialize()), ShipmentCancelRequestData)

    def test_cancel_shipment(self):
        with patch("karrio.mappers.smartkargo.proxy.lib.request") as mock:
            mock.return_value = ShipmentCancelResponse
            karrio.Shipment.cancel(self.ShipmentCancelRequest).from_(gateway)
            call_url = mock.call_args[1]["url"]
            self.assertIn("shipment/void?", call_url)
            self.assertIn("prefix=AXB", call_url)
            self.assertIn("airWaybill=01234567", call_url)

    def test_parse_shipment_cancel_response(self):
        with patch("karrio.mappers.smartkargo.proxy.lib.request") as mock:
            mock.return_value = ShipmentCancelResponse
            parsed_response = (
                karrio.Shipment.cancel(self.ShipmentCancelRequest)
                .from_(gateway)
                .parse()
            )
            self.assertListEqual(
                lib.to_dict(parsed_response),
                ParsedCancelShipmentResponse,
            )

    def test_parse_error_response(self):
        with patch("karrio.mappers.smartkargo.proxy.lib.request") as mock:
            mock.return_value = ErrorResponse
            parsed_response = (
                karrio.Shipment.create(self.ShipmentRequest).from_(gateway).parse()
            )
            self.assertListEqual(
                lib.to_dict(parsed_response),
                ParsedErrorResponse,
            )

    def test_parse_rejected_shipment_response(self):
        with patch("karrio.mappers.smartkargo.proxy.lib.request") as mock:
            mock.return_value = RejectedShipmentResponse
            parsed_response = (
                karrio.Shipment.create(self.ShipmentRequest).from_(gateway).parse()
            )
            self.assertListEqual(
                lib.to_dict(parsed_response),
                ParsedRejectedShipmentResponse,
            )


if __name__ == "__main__":
    unittest.main()


def _cpsc_customs(metadata: dict) -> dict:
    """Customs payload for one CPSC-flagged commodity carrying the given metadata.

    Mirrors the line that triggered TEL-312: a CPSC-regulated HTS on a commercial
    service, where the merchant answered the compliance question.
    """
    return {
        "commodities": [
            {
                "sku": "SKU-HOODIE-1",
                "hs_code": "6110202015",
                "quantity": 1,
                "weight": 0.45,
                "weight_unit": "KG",
                "description": "The Ellie Oversized Hoodie",
                "value_amount": 86.0,
                "value_currency": "USD",
                "origin_country": "CN",
                "metadata": metadata,
            }
        ],
        "incoterm": "DDU",
    }


# The non-CPSC keys every case below shares. Spelled out rather than abbreviated so
# that an unexpected extra key fails the assertion, which is the point: this change's
# whole risk is a single mis-keyed field name.
CustomItemBase = {
    "commercialValue": 86.0,
    "commercialValueCurrency": "USD",
    "description": "The Ellie Oversized Hoodie",
    "exportHsCode": "6110202015",
    "importHsCode": "6110202015",
    "manufactureCountryCode": "CN",
    "quantity": 1,
    "quantityUnit": "KG",
    "sku": "SKU-HOODIE-1",
    "weight": 0.45,
}

CpscExemptionMetadata = {"cpsc_shipper_exemption_declaration": True}
CpscCertificateMetadata = {
    "cpsc_certifier_id": "CERT12345678",
    "cpsc_product_id": "PROD98765432",
    "cpsc_certificate_version_id": "VER-2",
}
CpscCertificateFields = {
    "cpscCertifierId": "CERT12345678",
    "cpscProductId": "PROD98765432",
    "cpscCertificateVersionId": "VER-2",
}
FdaMetadata = {"fda_code": "16ABC01", "mid": "CNABCMAN123SHA"}
FdaFields = {"fdaCode": "16ABC01", "mid": "CNABCMAN123SHA"}


ReturnAddress = {
    "person_name": "Jane Doe",
    "address_line1": "123 Example Road",
    "city": "Example City",
    "postal_code": "90001",
    "country_code": "US",
}


ShipmentPayload = {
    "shipper": {
        "address_line1": "1 Broadway",
        "city": "Boston",
        "postal_code": "02142",
        "country_code": "US",
        "state_code": "MA",
        "person_name": "TESTER TEST",
        "company_name": "Test Company",
        "phone_number": "19999999999",
        "email": "test@test.com",
        "federal_tax_id": "US123456789",
    },
    "recipient": {
        "address_line1": "124 Main St",
        "address_line2": "Unit 4",
        "city": "Los Angeles",
        "postal_code": "98148",
        "country_code": "US",
        "state_code": "CA",
        "person_name": "Tester Tester",
        "phone_number": "8888347867",
        "email": "test2@test.com",
        "federal_tax_id": "US987654321",
    },
    "parcels": [
        {
            "weight": 10.0,
            "width": 20.0,
            "height": 20.0,
            "length": 20.0,
            "weight_unit": "LB",
            "dimension_unit": "IN",
            "description": "Test Products",
            "reference_number": "PKG-TEST-001",
        }
    ],
    "service": "smartkargo_standard",
    "reference": "SHIP-REQ-001",
    "options": {
        "insurance": 150.0,
        "smartkargo_commodity_type": "GEN-6501",
    },
}

ShipmentCancelPayload = {
    "shipment_identifier": "PKG-REF-001",
    "options": {
        "tracking_numbers": ["AXB01234567"],
        "prefix": "AXB",
        "air_waybill": "01234567",
    },
}

ShipmentRequestData = [
    {
        "issueDate": ANY,
        "packages": [
            {
                "channel": "Direct",
                "commodityType": "GEN-6501",
                "insuranceAmmount": 150.0,
                "deliveryType": "DoorToDoor",
                "dimensions": [
                    {
                        "grossWeight": 10.0,
                        "height": 20.0,
                        "length": 20.0,
                        "pieces": 1,
                        "width": 20.0,
                    }
                ],
                "grossVolumeUnityMeasure": "CFT",
                "grossWeightUnityMeasure": "LBR",
                "hasInsurance": True,
                "packageDescription": "Test Products",
                "participants": [
                    {
                        "account": "TEST_ACCOUNT",
                        "additionalId": "TEST_ID",
                        "city": "Boston",
                        "countryId": "US",
                        "email": "test@test.com",
                        "name": "Test Company",
                        "phoneNumber": "19999999999",
                        "postCode": "02142",
                        "primaryId": "TEST_ID",
                        "state": "MA",
                        "street": "1 Broadway",
                        "taxId": "US123456789",
                        "type": "Shipper",
                    },
                    {
                        "city": "Los Angeles",
                        "countryId": "US",
                        "email": "test2@test.com",
                        "name": "Tester Tester",
                        "phoneNumber": "8888347867",
                        "postCode": "98148",
                        "state": "CA",
                        "street": "124 Main St",
                        "street2": "Unit 4",
                        "taxId": "US987654321",
                        "type": "Consignee",
                    },
                ],
                "paymentMode": "PX",
                "reference": "PKG-TEST-001",
                "serviceType": "EST",
                "totalGrossWeight": 10.0,
                "totalPackages": 1,
                "totalPieces": 1,
            }
        ],
        "reference": "SHIP-REQ-001",
    }
]

ShipmentCancelRequestData = [
    {
        "airWaybill": "01234567",
        "prefix": "AXB",
    }
]

ShipmentResponse = """[{
  "exchangeId": "test-17f7-test-2382-test",
  "fileIdentifier": null,
  "siteId": "TEST",
  "inputType": "StandardJson",
  "status": "Processed",
  "valid": "Yes",
  "createdOn": "2021-06-28T03:08:30.1127523",
  "shipments": [
    {
      "issueDate": "2021-06-29T20:00:00",
      "siteId": "TEST",
      "headerReference": "ReferencesToBeSet",
      "packageReference": "2021-06-03-1",
      "prefix": "AXB",
      "airWaybill": "01234567",
      "barCode": "LASTMILE123456",
      "estimatedDeliveryDate": "2021-07-05T21:00:00",
      "commodityType": "GEN-6501",
      "serviceType": "EST",
      "origin": "YUL99",
      "destination": null,
      "packageDescription": "Test Products",
      "totalGrossWeight": 10.00,
      "totalPackages": 1.00,
      "totalPieces": 1.00,
      "currency": "USD",
      "insuranceRequired": true,
      "declaredValue": 150.00,
      "specialHandlingType": "INS",
      "deliveryRequestTime": "2021-06-28T03:08:30.1011107",
      "pickupRequestTime": "2021-06-28T03:08:30.1011081",
      "expectedSLAInHours": null,
      "paymentMode": "PX",
      "grossVolumeUnitMeasure": "CFT",
      "grossWeightUnitMeasure": "KG",
      "status": "Booked",
      "createdOn": "2021-06-28T03:08:30.1127526",
      "labelUrl": "https://api.smartkargo.com/label?prefix=AXB&airWaybill=01234567",
      "shippingFee": 8.50,
      "insurance": 2.00,
      "totalCharges": 0.00,
      "total": 10.50,
      "totalTax": 1.05
    }
  ],
  "validations": []
}]"""

ShipmentCancelResponse = """{
  "result": {
    "cancelled": true,
    "messages": null
  }
}"""

ErrorResponse = """{
  "status": "Failed",
  "valid": "No",
  "error": {
    "code": "INVALID_REQUEST",
    "message": "Invalid shipment request"
  },
  "validations": [
    {
      "code": "VAL001",
      "message": "Missing required field: weight"
    }
  ]
}"""

LabelResponse = """{
  "base64Content": "data:application/pdf;base64,JVBERi0xLjQKJeLjz9M="
}"""

ParsedShipmentResponse = [
    {
        "carrier_id": "smartkargo",
        "carrier_name": "smartkargo",
        "docs": {
            "label": "JVBERi0xLjQKJeLjz9M=",
        },
        "label_type": "PDF",
        "selected_rate": {
            "carrier_id": "smartkargo",
            "carrier_name": "smartkargo",
            "currency": "USD",
            "extra_charges": [
                {"amount": 8.5, "currency": "USD", "name": "Shipping Fee"},
                {"amount": 2.0, "currency": "USD", "name": "Insurance"},
                {"amount": 1.05, "currency": "USD", "name": "Tax"},
            ],
            "service": "smartkargo_standard",
            "total_charge": 10.5,
        },
        "meta": {
            "carrier_tracking_link": "https://www.deliverdirect.com/tracking?ref=AXB01234567",
            "estimated_delivery": "2021-07-05T21:00:00",
            "last_mile_tracking_number": "LASTMILE123456",
            "service_name": "smartkargo_standard",
            "smartkargo_air_waybill": "01234567",
            "smartkargo_header_reference": "ReferencesToBeSet",
            "smartkargo_label_url": "https://api.smartkargo.com/label?prefix=AXB&airWaybill=01234567",
            "smartkargo_origin": "YUL99",
            "smartkargo_package_reference": "2021-06-03-1",
            "smartkargo_prefix": "AXB",
            "smartkargo_service_type": "EST",
        },
        "shipment_identifier": "2021-06-03-1",
        "tracking_number": "AXB01234567",
    },
    [],
]

ParsedCancelShipmentResponse = [
    {
        "carrier_id": "smartkargo",
        "carrier_name": "smartkargo",
        "operation": "Cancel Shipment",
        "success": True,
    },
    [],
]

ParsedErrorResponse = [
    None,
    [
        {
            "carrier_id": "smartkargo",
            "carrier_name": "smartkargo",
            "code": "INVALID_REQUEST",
            "details": {},
            "message": "Invalid shipment request",
        },
    ],
]

RejectedShipmentResponse = """[{
  "exchangeId": "test-aaaa-bbbb-cccc-dddddddddddd",
  "fileIdentifier": null,
  "siteId": "TEST",
  "inputType": "StandardJson",
  "status": "Rejected",
  "valid": "No",
  "createdOn": "2025-01-15T10:30:00.0000000",
  "shipments": [
    {
      "issueDate": "2025-01-15T10:30:00",
      "siteId": "TEST",
      "headerReference": "#ORDER-TEST-001",
      "packageReference": "TEST-PKG-001",
      "status": "Rejected",
      "validations": [
        {
          "message": "171 The requested destination ZIP code is currently not serviceable"
        }
      ]
    }
  ],
  "validations": []
}]"""

ParsedRejectedShipmentResponse = [
    None,
    [
        {
            "carrier_id": "smartkargo",
            "carrier_name": "smartkargo",
            "code": "VALIDATION_ERROR",
            "details": {
                "header_reference": "#ORDER-TEST-001",
                "package_reference": "TEST-PKG-001",
                "shipment_status": "REJECTED",
            },
            "message": "171 The requested destination ZIP code is currently not serviceable",
        },
    ],
]
