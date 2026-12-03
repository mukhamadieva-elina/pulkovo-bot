import unittest

from pulkovo.flight_airports import airport_location
from pulkovo.flights import answer_query, format_flight, parse_board
from test_flight_cities import NOW, board_with, flight
from test_flights import records


class FlightAirportTests(unittest.TestCase):
    def test_known_unknown_and_missing_codes(self):
        for city, code, expected in (
            ('Москва (SVO)', '', 'Москва · Шереметьево (SVO)'),
            ('Москва', 'VKO', 'Москва · Внуково (VKO)'),
            ('Стамбул (SAW)', 'SAW', 'Стамбул · Сабиха Гекчен (SAW)'),
            ('Пекин', 'PKX', 'Пекин · Дасин (PKX)'),
            ('Дубай', 'DWC', 'Дубай · Аль-Мактум (DWC)'),
            ('Город', 'XYZ', 'Город (XYZ)'),
            ('Москва', '', 'Москва'),
            ('Москва', 'invalid', 'Москва'),
        ):
            with self.subTest(city=city, code=code):
                self.assertEqual(airport_location(city, code), expected)

    def test_departure_uses_destination_not_next_airport(self):
        data=records('departure')[:1]
        data[0].update(OD_RAP_DESTINATION_NAME_RU='Москва', OD_RAP_CODE_DESTINATION='SVO',
                       OD_RAP_NEXT_NAME_RU='Казань', OD_RAP_CODE_NEXT='KZN')
        row=parse_board(data,'departure')[0]
        text=format_flight(row,row.number)
        self.assertIn('Санкт-Петербург → Москва · Шереметьево (SVO)',text)
        self.assertIn('Через: Казань (KZN)',text)

    def test_arrival_airport_corresponds_to_selected_city(self):
        data=records('arrival')[:1]
        data[0].update(OA_RAP_ORIGIN_NAME_RU='Москва', OA_RAP_CODE_ORIGIN='DME',
                       OA_RAP_PREVIOUS_NAME_RU='Стамбул', OA_RAP_CODE_PREVIOUS='SAW')
        row=parse_board(data,'arrival')[0]
        self.assertIn('Стамбул · Сабиха Гекчен (SAW) → Санкт-Петербург',format_flight(row,row.number))
        data[0]['OA_RAP_PREVIOUS_NAME_RU']={}
        row=parse_board(data,'arrival')[0]
        self.assertEqual(row.airport_code,'DME')
        self.assertIn('Москва · Домодедово (DME) → Санкт-Петербург',format_flight(row,row.number))

    def test_city_results_distinguish_airports_without_merging(self):
        rows=[flight(city='Москва',airport_code=code) for code in ('SVO','DME','VKO')]
        result=answer_query(dict(mode='city',city='москва',nearest=True,direction='departure'),board_with(*rows),now=NOW)
        for name in ('Шереметьево (SVO)','Домодедово (DME)','Внуково (VKO)'):
            self.assertIn(name,result.text)

    def test_airport_filter_uses_separate_source_code(self):
        rows=[flight(city='Москва',airport_code=code) for code in ('SVO','DME')]
        result=answer_query(dict(mode='city',city='москва шереметьево',nearest=True,direction='departure'),board_with(*rows),now=NOW)
        self.assertIn('Шереметьево (SVO)',result.text)
        self.assertNotIn('Домодедово',result.text)

    def test_ambiguous_flight_lists_airports(self):
        rows=[flight(city='Москва',airport_code=code) for code in ('SVO','DME')]
        result=answer_query(dict(number='SU1',date='2026-11-26',direction='departure'),board_with(*rows),now=NOW)
        self.assertIn('Шереметьево (SVO)',result.text)
        self.assertIn('Домодедово (DME)',result.text)

    def test_counters_do_not_imply_check_in_is_open(self):
        data=records('departure')[:1]
        row=data[0]
        for field in ('STATUS_RU','STATUS_EN','ATD','OFFBLOCK','BOARDING_END_ACTUAL',
                      'BOARDING_BEGIN_ACTUAL','COUNTER_END_ACTUAL'):
            row['OD_'+field]={}
        row['OD_COUNTERS']='101-103'
        parsed=parse_board(data,'departure')[0]
        self.assertEqual(parsed.status,'Статус не указан на табло')
        self.assertEqual(parsed.counters,'101-103')
        row['OD_STATUS_RU']='Регистрация'
        self.assertEqual(parse_board(data,'departure')[0].status,'Регистрация')
