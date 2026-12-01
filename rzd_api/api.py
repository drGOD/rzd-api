from __future__ import annotations

from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import Config
from .exceptions import RzdSchemaError, RzdValidationError
from .models import (
    Airport,
    CarGroup,
    CarImage,
    CarImagesResult,
    Carriage,
    CarriageResult,
    CarScheme,
    CityTransportHubs,
    JsonObject,
    MinimalPrice,
    MinimalPricingResult,
    RouteStation,
    RouteStationsResult,
    RouteVariant,
    Station,
    TrainAvailability,
    TrainAvailabilityResult,
    TrainRoute,
    TrainSearchResult,
)
from .query import JsonPayload, RzdTransport


class RzdApi:
    """Internal endpoint adapter for ticket.rzd.ru API v1."""

    def __init__(self, config: Config, transport: RzdTransport | None = None) -> None:
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        parsed_base_url = urlsplit(self.base_url)
        site_url = urlunsplit((parsed_base_url.scheme, parsed_base_url.netloc, "", "", ""))
        self.b2b_base_url = (config.b2b_base_url or f"{site_url}/apib2b/p").rstrip("/")
        self._isdk_suggest_url = f"{site_url}/isdk/suggests"
        self.transport = transport or RzdTransport(config)

    def get_train_routes(
        self,
        *,
        origin: str,
        destination: str,
        departure_date: str,
        adults: int,
        children: int,
    ) -> list[TrainRoute]:
        return self.get_train_search_result(
            origin=origin,
            destination=destination,
            departure_date=departure_date,
            adults=adults,
            children=children,
        ).trains

    def get_train_search_result(
        self,
        *,
        origin: str,
        destination: str,
        departure_date: str,
        adults: int,
        children: int,
    ) -> TrainSearchResult:
        payload = self.transport.request_json(
            "GET",
            f"{self.base_url}/railway-service/prices/train-pricing",
            params={
                "service_provider": "B2B_RZD",
                "getByLocalTime": "true",
                "carGrouping": "DontGroup",
                "origin": origin,
                "destination": destination,
                "departureDate": departure_date,
                "specialPlacesDemand": "StandardPlacesAndForDisabledPersons",
                "carIssuingType": "Passenger",
                "getTrainsFromSchedule": "true",
                "adultPassengersQuantity": adults,
                "childrenPassengersQuantity": children,
                "hasPlacesForLargeFamily": "false",
            },
        )
        nodes = self._train_nodes(payload)
        root = payload if isinstance(payload, dict) else {}
        if isinstance(root.get("data"), dict):
            root = root["data"]
        return TrainSearchResult(
            trains=[self._parse_train(node) for node in nodes],
            origin_code=self._string(root, "OriginCode", "OriginStationCode"),
            destination_code=self._string(root, "DestinationCode", "DestinationStationCode"),
            origin_name=self._string(root, "OriginStationName"),
            destination_name=self._string(root, "DestinationStationName"),
            moscow_time=self._string(root, "MoscowDateTime"),
            partial=self._boolean(root, "NotAllTrainsReturned"),
            raw=root,
        )

    def get_train_availability(
        self,
        *,
        origin: str,
        destination: str,
        date_from: str,
        date_to: str,
    ) -> TrainAvailabilityResult:
        payload = self.transport.request_json(
            "GET",
            f"{self.base_url}/railway-service/train-availability",
            params={
                "from": date_from,
                "to": date_to,
                "originStationCode": origin,
                "destinationStationCode": destination,
            },
        )
        root = self._object_payload(payload, "train-availability")
        item_nodes = self._object_list(root, "AvailabilityItems", "train-availability")
        items: list[TrainAvailability] = []
        for node in item_nodes:
            value = self._string(node, "Date")
            if value is None:
                raise RzdSchemaError("A train-availability item has no Date field.")
            items.append(TrainAvailability(date=value, raw=node))
        return TrainAvailabilityResult(
            origin_code=self._required_string(root, "OriginCode", "train-availability"),
            destination_code=self._required_string(root, "DestinationCode", "train-availability"),
            items=items,
            raw=root,
        )

    def get_minimal_pricing(
        self,
        *,
        origin: str,
        destination: str,
        date_from: str,
    ) -> MinimalPricingResult:
        payload = self.transport.request_json(
            "GET",
            f"{self.base_url}/railway-service/train-minimal-pricing",
            params={
                "dateFrom": date_from,
                "originCode": origin,
                "destinationCode": destination,
            },
        )
        root = self._object_payload(payload, "train-minimal-pricing")
        if all(
            key in root and root[key] is None
            for key in ("OriginStationCode", "DestinationStationCode", "PriceByDepartureDates")
        ):
            return MinimalPricingResult(origin, destination, raw=root)
        price_nodes = self._object_list(root, "PriceByDepartureDates", "train-minimal-pricing")
        prices: list[MinimalPrice] = []
        for node in price_nodes:
            value = self._string(node, "DepatureDate", "DepartureDate")
            if value is None:
                raise RzdSchemaError("A train-minimal-pricing item has no departure date.")
            carriers = node.get("Carriers")
            if not isinstance(carriers, list) or not all(
                isinstance(carrier, dict) for carrier in carriers
            ):
                raise RzdSchemaError(
                    "A train-minimal-pricing item contains an invalid Carriers field."
                )
            prices.append(
                MinimalPrice(
                    date=value,
                    min_price=self._number(node, "MinPrice"),
                    disabled_place_min_price=self._number(node, "DisabledPlaceMinPrice"),
                    carriers=carriers,
                    raw=node,
                )
            )
        return MinimalPricingResult(
            origin_code=self._required_string(root, "OriginStationCode", "train-minimal-pricing"),
            destination_code=self._required_string(
                root, "DestinationStationCode", "train-minimal-pricing"
            ),
            prices=prices,
            raw=root,
        )

    def find_stations(
        self,
        *,
        query: str,
        transport_type: str,
        group_results: bool,
    ) -> list[Station]:
        payload = self._get_station_suggestions(
            self.config.station_search_url or f"{self.base_url}/suggests",
            query=query,
            transport_type=transport_type,
            group_results=group_results,
        )
        nodes = self._suggestion_nodes(payload)
        if not self._station_nodes_match_schema(nodes):
            raise RzdSchemaError(
                "The station suggestion response contains unsupported station nodes."
            )
        stations = list(self._parse_station_nodes(nodes))
        unique: dict[tuple[str, str, str | None, str | None, str], Station] = {}
        for station in stations:
            unique[
                (
                    station.name,
                    station.code,
                    station.node_id,
                    station.city_id,
                    str(station.codes.get("Cbdpr") or ""),
                )
            ] = station
        return list(unique.values())

    def get_city_transport_hubs(self, *, city: str, region_iso: str | None) -> CityTransportHubs:
        language = self.config.language
        nodes = self._get_city_suggestions(city, language)
        cities = self._matching_cities(city, region_iso, nodes)
        russian_nodes = nodes
        if language == "en" and nodes:
            russian_nodes = self._get_city_suggestions(city, "ru")
            cities = cities or self._matching_cities(city, region_iso, russian_nodes)
        elif not cities and nodes:
            cities = self._matching_cities(city, region_iso, self._get_city_suggestions(city, "en"))
        if not cities:
            return CityTransportHubs()
        if len(cities) > 1:
            regions = sorted({str(node.get("RegionISO") or "unknown") for node in cities.values()})
            raise RzdValidationError(
                f"Ambiguous city {city!r} ({', '.join(regions)}). Specify region_iso."
            )

        city_id, locality = next(iter(cities.items()))
        # RZD matches more railway nodes when queried by the city's Russian name.
        russian_name = next(
            (
                name
                for node in russian_nodes
                if "locality" in node["Types"]
                and self._string(node, "CityId") == city_id
                and (name := self._string(node, "Name", "NameRu"))
            ),
            city,
        )
        if russian_name.casefold() != city.casefold():
            nodes = self._get_city_suggestions(russian_name, language)
        hubs = [
            node
            for node in nodes
            if self._string(node, "CityId") == city_id and "locality" not in node["Types"]
        ]
        railway_stations = self._city_railway_stations(locality, hubs)
        airports: dict[str, Airport] = {}
        for node in hubs:
            if "avia" not in node["Types"]:
                continue
            iata_code = self._station_codes(node).get("Avia")
            if iata_code is not None and not isinstance(iata_code, str):
                raise RzdSchemaError("Station Codes.Avia must be a string.")
            name = self._string(node, "Name", "NameRu")
            if name and iata_code:
                airports.setdefault(
                    iata_code,
                    Airport(
                        name=name,
                        iata_code=iata_code,
                        city_id=city_id,
                        node_id=self._string(node, "NodeId"),
                        raw=node,
                    ),
                )
        return CityTransportHubs(
            railway_stations=railway_stations, airports=list(airports.values())
        )

    def _get_city_suggestions(self, city: str, language: str) -> list[JsonObject]:
        payload = self._get_station_suggestions(
            self._isdk_suggest_url,
            query=city,
            transport_type="rail,suburban,avia",
            group_results=False,
            language=language,
        )
        endpoint = "ISDK suggests"
        nodes = self._object_list(
            self._object_payload(payload, endpoint), "transport_node_suggests", endpoint
        )
        if any(not isinstance(node.get("Types"), list) for node in nodes):
            raise RzdSchemaError("ISDK suggestion Types must be a list.")
        return nodes

    def _get_station_suggestions(
        self,
        url: str,
        *,
        query: str,
        transport_type: str,
        group_results: bool,
        language: str | None = None,
    ) -> JsonPayload:
        return self.transport.request_json(
            "GET",
            url,
            params={
                "Query": query,
                "TransportType": transport_type,
                "GroupResults": str(group_results).lower(),
                "RailwaySortPriority": "true",
                "SynonymOn": 1,
                "Language": language or self.config.language,
            },
        )

    @classmethod
    def _matching_cities(
        cls, city: str, region_iso: str | None, nodes: list[JsonObject]
    ) -> dict[str, JsonObject]:
        normalized_city = city.casefold().replace("ё", "е")
        localities = {
            city_id: node
            for node in nodes
            if "locality" in node["Types"]
            and (name := cls._string(node, "Name", "NameRu"))
            and name.casefold().replace("ё", "е") == normalized_city
            and (region_iso is None or node.get("RegionISO") == region_iso)
            and (city_id := cls._string(node, "CityId"))
        }
        cities = {
            city_id: node
            for city_id, node in localities.items()
            if node.get("SubType") in ("Город", "City")
        }
        return cities or localities

    @classmethod
    def _city_railway_stations(cls, locality: JsonObject, hubs: list[JsonObject]) -> list[Station]:
        # The city has a separate Stations list that also includes commuter stops.
        codes = cls._station_codes(locality)
        passenger_codes = set(str(codes.get("Cbdpr") or "").split(",")) - {""}
        railway_codes = {
            code
            for key in ("Railway", "ForeignRailway", "Movista")
            for code in str(codes.get(key) or "").split(",")
            if code
        }
        stations: dict[str, Station] = {}
        for station in cls._parse_station_nodes(
            node for node in hubs if "railway" in node["Types"]
        ):
            if str(station.codes.get("Cbdpr")) in passenger_codes or station.code in railway_codes:
                stations.setdefault(station.code, station)
        return list(stations.values())

    def get_carriages(
        self,
        *,
        origin: str,
        destination: str,
        departure_date: str,
        train_number: str,
        provider: str,
    ) -> CarriageResult:
        payload = self.transport.request_json(
            "POST",
            f"{self.b2b_base_url}/Railway/V1/Search/CarPricing",
            params={"service_provider": "B2B_RZD", "isBonusPurchase": "false"},
            json_body={
                "OriginCode": origin,
                "DestinationCode": destination,
                "Provider": provider,
                "DepartureDate": departure_date,
                "TrainNumber": train_number,
                "SpecialPlacesDemand": "StandardPlacesAndForDisabledPersons",
                "OnlyFpkBranded": False,
                "HasPlacesForLargeFamily": False,
                "CarIssuingType": "Passenger",
            },
        )
        root = self._object_payload(payload, "carriage")
        car_nodes = self._car_nodes(root)
        train_info = root.get("TrainInfo")
        if not isinstance(train_info, dict):
            raise RzdSchemaError("The carriage response has no supported TrainInfo object.")
        document_types = root.get("AllowedDocumentTypes")
        if not isinstance(document_types, list) or not all(
            isinstance(value, str) for value in document_types
        ):
            raise RzdSchemaError(
                "The carriage response contains an invalid AllowedDocumentTypes field."
            )
        return CarriageResult(
            cars=[self._parse_carriage(node) for node in car_nodes],
            train_number=self._string(train_info, "TrainNumber"),
            origin_code=self._string(root, "OriginCode"),
            destination_code=self._string(root, "DestinationCode"),
            departure_time=self._string(train_info, "DepartureDateTime", "LocalDepartureDateTime"),
            route_policy=self._string(root, "RoutePolicy"),
            booking_system=self._string(root, "BookingSystem"),
            allowed_document_types=document_types,
            origin_retrieval_date=self._string(root, "OriginRetrievalDate"),
            raw=root,
        )

    def get_car_scheme(
        self,
        *,
        car_sub_type: str,
        car_number: str,
        service_class: str,
        carrier: str,
        train_number: str,
        departure_date: str,
        car_numeration: str,
    ) -> CarScheme:
        payload = self.transport.request_json(
            "GET",
            f"{self.base_url}/railway-service/carscheme",
            params=self._car_metadata_params(
                car_sub_type=car_sub_type,
                car_number=car_number,
                service_class=service_class,
                carrier=carrier,
                train_number=train_number,
                departure_date=departure_date,
                car_numeration=car_numeration,
            ),
        )
        root = self._object_payload(payload, "car scheme")
        return self._parse_car_scheme(root)

    def get_car_images(
        self,
        *,
        car_sub_type: str,
        car_number: str,
        service_class: str,
        carrier: str,
        train_number: str,
        departure_date: str,
        car_numeration: str,
    ) -> CarImagesResult:
        payload = self.transport.request_json(
            "GET",
            f"{self.base_url}/railway-service/carimage/list",
            params=self._car_metadata_params(
                car_sub_type=car_sub_type,
                car_number=car_number,
                service_class=service_class,
                carrier=carrier,
                train_number=train_number,
                departure_date=departure_date,
                car_numeration=car_numeration,
            ),
        )
        root = self._object_payload(payload, "car images")
        image_nodes = self._object_list(root, "Images", "car images")
        return CarImagesResult(
            scheme_id=self._integer(root, "SchemeId"),
            car_sub_type=self._string(root, "CarSubType"),
            images=[self._parse_car_image(node) for node in image_nodes],
            raw=root,
        )

    def get_route_stations(
        self,
        *,
        origin: str,
        destination: str,
        departure_date: str,
        train_number: str,
        provider: str,
    ) -> RouteStationsResult:
        payload = self.transport.request_json(
            "GET",
            f"{self.b2b_base_url}/Railway/V1/Search/TrainRoute",
            params={
                "TrainNumber": train_number,
                "Origin": origin,
                "Destination": destination,
                "DepartureDate": departure_date,
                "Provider": provider,
                "GetNewRoute": "true",
                "service_provider": "B2B_RZD",
            },
        )
        root = self._object_payload(payload, "route stations")
        route_nodes = self._object_list(root, "Routes", "route stations")
        if not route_nodes:
            raise RzdSchemaError("The route-stations response contains no routes.")
        routes = [
            RouteVariant(
                train_number=self._string(route, "TrainNumber") or train_number,
                stations=[
                    self._parse_route_station(node)
                    for node in self._object_list(route, "RouteStops", "route stations")
                ],
                raw=route,
                route_name=self._string(route, "Name"),
                origin_name=self._string(route, "OriginName"),
                destination_name=self._string(route, "DestinationName"),
            )
            for route in route_nodes
        ]
        first_route = routes[0]

        return RouteStationsResult(
            train_number=first_route.train_number,
            stations=list(first_route.stations),
            raw=root,
            route_name=first_route.route_name,
            origin_name=first_route.origin_name,
            destination_name=first_route.destination_name,
            routes=routes,
        )

    @staticmethod
    def _train_nodes(payload: JsonPayload) -> list[JsonObject]:
        value: Any = payload
        if isinstance(payload, dict):
            if isinstance(payload.get("data"), dict):
                value = payload["data"]
            if isinstance(value, dict):
                value = value.get("Trains") if "Trains" in value else value.get("trains")
        if not isinstance(value, list):
            raise RzdSchemaError("The train-pricing response has no supported trains list.")
        if not all(isinstance(node, dict) for node in value):
            raise RzdSchemaError("Every train-pricing item must be an object.")
        return value

    @classmethod
    def _parse_train(cls, node: JsonObject) -> TrainRoute:
        number = cls._string(node, "TrainNumber", "trainNumber")
        display_number = cls._string(node, "DisplayTrainNumber", "displayTrainNumber")
        if not number and not display_number:
            raise RzdSchemaError("A train item does not contain a train number.")

        group_nodes = node.get("CarGroups") if "CarGroups" in node else node.get("carGroups")
        if group_nodes is None and "CarGroups" not in node and "carGroups" not in node:
            groups: list[CarGroup] = []
            available_places = None
        else:
            if group_nodes is None:
                raise RzdSchemaError("A train item contains an invalid CarGroups field.")
            if not isinstance(group_nodes, list) or not all(
                isinstance(group, dict) for group in group_nodes
            ):
                raise RzdSchemaError("A train item contains an invalid CarGroups field.")
            groups = [cls._parse_car_group(group) for group in group_nodes]
            available_places = cls._aggregate_places(groups)
        min_price = cls._number(node, "MinPrice", "minPrice")
        if min_price is None:
            prices = [group.min_price for group in groups if group.min_price is not None]
            min_price = min(prices) if prices else None

        return TrainRoute(
            number=number or display_number or "",
            display_number=display_number,
            origin_name=cls._string(node, "OriginStationName", "originStationName"),
            destination_name=cls._string(node, "DestinationStationName", "destinationStationName"),
            departure_time=cls._string(
                node,
                "DepartureDateTime",
                "departureDateTime",
                "LocalDepartureDateTime",
                "localDepartureDateTime",
            ),
            arrival_time=cls._string(
                node,
                "ArrivalDateTime",
                "arrivalDateTime",
                "LocalArrivalDateTime",
                "localArrivalDateTime",
            ),
            min_price=min_price,
            available_places=available_places,
            car_groups=groups,
            raw=node,
            route_number=cls._string(node, "TrainNumberToGetRoute", "trainNumberToGetRoute"),
            origin_code=cls._string(node, "OriginStationCode", "originStationCode"),
            destination_code=cls._string(node, "DestinationStationCode", "destinationStationCode"),
            provider=cls._string(node, "Provider", "provider"),
            local_departure_time=cls._string(
                node, "LocalDepartureDateTime", "localDepartureDateTime"
            ),
            local_arrival_time=cls._string(node, "LocalArrivalDateTime", "localArrivalDateTime"),
            moscow_departure_time=cls._string(node, "DepartureDateTime", "departureDateTime"),
            moscow_arrival_time=cls._string(node, "ArrivalDateTime", "arrivalDateTime"),
        )

    @classmethod
    def _parse_car_group(cls, node: JsonObject) -> CarGroup:
        return CarGroup(
            car_type=cls._string(node, "CarType", "carType", "Type", "type"),
            min_price=cls._number(node, "MinPrice", "minPrice", "Price", "price"),
            available_places=cls._available_places(node),
            raw=node,
        )

    @classmethod
    def _parse_carriage(cls, node: JsonObject) -> Carriage:
        services = node.get("Services", [])
        if not isinstance(services, list) or not all(isinstance(item, str) for item in services):
            raise RzdSchemaError("A carriage item contains an invalid Services field.")
        return Carriage(
            number=cls._string(node, "CarNumber", "carNumber", "Number", "number"),
            car_type=cls._string(node, "CarType", "carType", "Type", "type"),
            min_price=cls._number(node, "MinPrice", "minPrice", "Price", "price"),
            available_places=cls._available_places(node),
            raw=node,
            max_price=cls._number(node, "MaxPrice"),
            service_cost=cls._number(node, "ServiceCost"),
            car_sub_type=cls._string(node, "CarSubType"),
            car_type_name=cls._string(node, "CarTypeName"),
            service_class=cls._string(node, "ServiceClass"),
            service_class_name=cls._string(node, "ServiceClassNameRu", "ServiceClassNameEn"),
            scheme_id=cls._integer(node, "RailwayCarSchemeId"),
            scheme_name=cls._string(node, "CarSchemeName"),
            carrier=cls._string(node, "Carrier"),
            carrier_display_name=cls._string(node, "CarrierDisplayName"),
            direction=cls._string(node, "CarDirection"),
            numeration=cls._string(node, "CarNumeration"),
            train_number=cls._string(node, "TrainNumber"),
            free_places=cls._string(node, "FreePlaces"),
            services=services,
            has_images=cls._boolean(node, "HasImages"),
        )

    @classmethod
    def _parse_car_scheme(cls, node: JsonObject) -> CarScheme:
        return CarScheme(
            scheme_id=cls._integer(node, "SchemeId"),
            car_sub_type=cls._string(node, "CarSubType"),
            start_date=cls._string(node, "StartDate"),
            end_date=cls._string(node, "EndDate"),
            train_number=cls._string(node, "TrainNumber"),
            carrier=cls._string(node, "Carrier"),
            car_number=cls._string(node, "CarNumber"),
            service_class=cls._string(node, "ServiceClass"),
            first_storey=cls._string(node, "PcSchemeFirstStorey"),
            second_storey=cls._string(node, "PcSchemeSecondStorey"),
            mobile_first_storey=cls._string(node, "MobileSchemeFirstVertStorey"),
            mobile_second_storey=cls._string(node, "MobileSchemeSecondVertStorey"),
            direction=cls._string(node, "Direction"),
            raw=node,
        )

    @classmethod
    def _parse_car_image(cls, node: JsonObject) -> CarImage:
        return CarImage(
            image_id=cls._integer(node, "RailwayCarImageId"),
            title_ru=cls._string(node, "TitleRu"),
            title_en=cls._string(node, "TitleEn"),
            preview=cls._string(node, "Preview"),
            content=cls._string(node, "Content"),
            sequence_number=cls._integer(node, "SequenceNumber"),
            raw=node,
        )

    @classmethod
    def _parse_route_station(cls, node: JsonObject) -> RouteStation:
        if not cls._string(node, "StationName", "stationName", "Name", "name") and not cls._string(
            node, "StationCode", "stationCode", "Code", "code"
        ):
            raise RzdSchemaError("A route stop has neither a station name nor a station code.")
        return RouteStation(
            name=cls._string(node, "StationName", "stationName", "Name", "name"),
            code=cls._string(node, "StationCode", "stationCode", "Code", "code"),
            arrival_time=cls._string(
                node, "ArrivalDateTime", "arrivalDateTime", "ArrivalTime", "arrivalTime"
            ),
            departure_time=cls._string(
                node,
                "DepartureDateTime",
                "departureDateTime",
                "DepartureTime",
                "departureTime",
            ),
            distance=cls._integer(node, "Distance", "distance"),
            raw=node,
            city_name=cls._string(node, "CityName"),
            local_arrival_time=cls._string(node, "LocalArrivalDateTime", "LocalArrivalTime"),
            local_departure_time=cls._string(node, "LocalDepartureDateTime", "LocalDepartureTime"),
            stop_duration=cls._number(node, "StopDuration"),
            time_description=cls._string(node, "TimeDescription"),
            days_from_origin=cls._integer(node, "DaysFromFormingStation"),
            time_zone_difference=cls._integer(node, "TimeZoneDifference"),
            actual_movement=cls._actual_movement(node.get("ActualMovement")),
            is_cutaway_station=cls._boolean(node, "IsCutawayStation"),
        )

    @classmethod
    def _suggestion_nodes(cls, payload: JsonPayload) -> list[Any]:
        if isinstance(payload, list):
            return payload
        for key in ("transport_node_suggests", "suggestions", "items", "data"):
            value = payload.get(key)
            if isinstance(value, list):
                return value
            if key in payload:
                raise RzdSchemaError(f"The station suggestion '{key}' field must be a list.")
        category_keys = ("city", "train", "suburban", "bus")
        if any(key in payload for key in category_keys):
            nodes: list[Any] = []
            for key in category_keys:
                if key not in payload:
                    continue
                value = payload[key]
                if not isinstance(value, list):
                    raise RzdSchemaError(f"The station suggestion '{key}' field must be a list.")
                nodes.extend(value)
            return nodes
        if not payload:
            return []
        raise RzdSchemaError("The station suggestion response has no supported items list.")

    @classmethod
    def _parse_station_nodes(cls, nodes: Iterable[Any]) -> Iterable[Station]:
        for node in nodes:
            if not isinstance(node, dict):
                continue
            codes = cls._station_codes(node)
            code = cls._station_railway_code(node, codes)
            name = cls._string(node, "NameRu", "nameRu", "name", "Name", "n", "title")
            if code and name:
                yield Station(
                    name=name,
                    code=code,
                    raw=node,
                    node_id=cls._string(node, "nodeId", "NodeId", "id", "Id"),
                    node_type=cls._string(node, "nodeType", "NodeType", "SubType"),
                    transport_type=cls._string(node, "transportType", "TransportType"),
                    region=cls._string(node, "region", "Region", "Description"),
                    city_id=cls._string(node, "CityId", "cityId"),
                    timezone=cls._string(node, "Timezone", "timezone"),
                    codes=codes,
                    station_codes=cls._child_station_codes(node),
                    country=cls._string(node, "CountryISO", "country", "Country"),
                )
                continue
            if "Codes" in node or "codes" in node:
                # A valid non-railway suggestion must not become a railway station code.
                continue
            for key in ("stations", "items", "children", "Children"):
                nested = node.get(key)
                if isinstance(nested, list):
                    yield from cls._parse_station_nodes(nested)

    @classmethod
    def _station_nodes_match_schema(cls, nodes: Iterable[Any]) -> bool:
        for node in nodes:
            if not isinstance(node, dict):
                return False
            codes = cls._station_codes(node)
            code = cls._station_railway_code(node, codes)
            name = cls._string(node, "NameRu", "nameRu", "name", "Name", "n", "title")
            if name and (code or "Codes" in node or "codes" in node):
                cls._child_station_codes(node)
                continue

            nested_values = [
                node[key] for key in ("stations", "items", "children", "Children") if key in node
            ]
            if not nested_values:
                return False
            for nested in nested_values:
                if not isinstance(nested, list) or not cls._station_nodes_match_schema(nested):
                    return False
        return True

    @staticmethod
    def _station_railway_code(node: JsonObject, codes: JsonObject) -> str | None:
        for key in ("ExpressCode", "expressCode", "code", "Code", "c"):
            value = node.get(key)
            if value is None or value == "":
                continue
            if isinstance(value, bool) or not isinstance(value, (str, int)):
                raise RzdSchemaError(f"Station {key} must be a string or integer.")
            return str(value)
        value = codes.get("Railway")
        return str(value) if value is not None and value != "" else None

    @staticmethod
    def _station_codes(node: JsonObject) -> JsonObject:
        value = node.get("Codes", node.get("codes", {}))
        if not isinstance(value, dict):
            raise RzdSchemaError("Station Codes must be an object.")
        for key in ("Railway", "Cbdpr"):
            code = value.get(key)
            if code is not None and (isinstance(code, bool) or not isinstance(code, (str, int))):
                raise RzdSchemaError(f"Station Codes.{key} must be a string or integer.")
        return dict(value)

    @classmethod
    def _child_station_codes(cls, node: JsonObject) -> list[str]:
        if "Stations" not in node:
            return []
        children = cls._object_list(node, "Stations", "station suggestion")
        return list(
            dict.fromkeys(
                code
                for child in children
                if (code := cls._string(cls._station_codes(child), "Railway"))
            )
        )

    @staticmethod
    def _actual_movement(value: Any) -> bool | None:
        # Adapted from OvaleZ/rzd-api e117722; tolerate only this optional field.
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in (0, 1):
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
            return value.strip().lower() == "true"
        return None

    @staticmethod
    def _car_nodes(root: JsonObject) -> list[JsonObject]:
        candidates: list[Any] = [root.get("cars"), root.get("Cars")]
        for data_key in ("data", "Data"):
            data = root.get(data_key)
            if isinstance(data, dict):
                candidates.extend([data.get("cars"), data.get("Cars")])
        value = next((candidate for candidate in candidates if candidate is not None), None)
        if not isinstance(value, list):
            raise RzdSchemaError("The carriage response has no supported cars list.")
        if not all(isinstance(node, dict) for node in value):
            raise RzdSchemaError("Every carriage item must be an object.")
        return value

    @staticmethod
    def _object_list(root: JsonObject, key: str, endpoint: str) -> list[JsonObject]:
        value = root.get(key)
        if not isinstance(value, list):
            raise RzdSchemaError(f"The {endpoint} response has no supported {key} list.")
        if not all(isinstance(node, dict) for node in value):
            raise RzdSchemaError(f"Every {endpoint} {key} item must be an object.")
        return value

    @staticmethod
    def _object_payload(payload: JsonPayload, endpoint: str) -> JsonObject:
        if not isinstance(payload, dict):
            raise RzdSchemaError(f"The {endpoint} response must be an object.")
        return payload

    @classmethod
    def _required_string(cls, node: JsonObject, key: str, endpoint: str) -> str:
        value = cls._string(node, key)
        if value is None:
            raise RzdSchemaError(f"The {endpoint} response has no {key} field.")
        return value

    @staticmethod
    def _car_metadata_params(
        *,
        car_sub_type: str,
        car_number: str,
        service_class: str,
        carrier: str,
        train_number: str,
        departure_date: str,
        car_numeration: str,
    ) -> dict[str, str]:
        return {
            "CarSubType": car_sub_type,
            "CarNumber": car_number,
            "ServiceClass": service_class,
            "Carrier": carrier,
            "TrainNumber": train_number,
            "DepartureDate": departure_date,
            "CarNumeration": car_numeration,
        }

    @classmethod
    def _available_places(cls, node: JsonObject) -> int | None:
        for key in (
            "TotalPlaceQuantity",
            "totalPlaceQuantity",
            "PlaceQuantity",
            "placeQuantity",
            "FreePlaces",
            "freePlaces",
        ):
            value = cls._coerce_int(node.get(key))
            if value is not None:
                return value

        category_values = [
            cls._coerce_int(node.get(key))
            for key in (
                "LowerPlaceQuantity",
                "lowerPlaceQuantity",
                "UpperPlaceQuantity",
                "upperPlaceQuantity",
                "SideLowerPlaceQuantity",
                "sideLowerPlaceQuantity",
                "SideUpperPlaceQuantity",
                "sideUpperPlaceQuantity",
            )
            if key in node
        ]
        if category_values and all(value is not None for value in category_values):
            return sum(value for value in category_values if value is not None)
        return None

    @staticmethod
    def _aggregate_places(groups: list[CarGroup]) -> int | None:
        if not groups:
            return 0
        values = [group.available_places for group in groups]
        if any(value is None for value in values):
            return None
        return sum(value for value in values if value is not None)

    @staticmethod
    def _string(node: JsonObject, *keys: str) -> str | None:
        for key in keys:
            value = node.get(key)
            if value not in (None, ""):
                return str(value)
        return None

    @classmethod
    def _number(cls, node: JsonObject, *keys: str) -> float | None:
        for key in keys:
            value = node.get(key)
            if value in (None, "") or isinstance(value, bool):
                continue
            try:
                return float(str(value))
            except (TypeError, ValueError):
                raise RzdSchemaError(f"Field {key} must be numeric.") from None
        return None

    @classmethod
    def _integer(cls, node: JsonObject, *keys: str) -> int | None:
        for key in keys:
            if key in node:
                value = cls._coerce_int(node.get(key))
                if value is None and node.get(key) not in (None, ""):
                    raise RzdSchemaError(f"Field {key} must be an integer.")
                return value
        return None

    @staticmethod
    def _boolean(node: JsonObject, *keys: str) -> bool | None:
        for key in keys:
            if key not in node or node[key] is None:
                continue
            value = node[key]
            if not isinstance(value, bool):
                raise RzdSchemaError(f"Field {key} must be a boolean.")
            return value
        return None

    @staticmethod
    def _coerce_int(value: Any) -> int | None:
        if value in (None, "") or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def close(self) -> None:
        self.transport.close()
