"""Short Russian facts for Telegram messages, curated from the linked sources."""
import json
from pathlib import Path


CURATED_FACTS = (
    # Cornell University, feline communication: https://news.cornell.edu/stories/2002/05/meow-isnt-language-enough-manage-humans
    "Домашние кошки используют мяуканье, чтобы привлечь внимание человека.",
    # Aquariums and NOAA
    # https://www.noaa.gov/stories/love-is-in-air-and-sea-5-facts-about-affections-of-marine-creatures
    "У осьминога три сердца: два качают кровь к жабрам, третье — по всему телу.",
    # https://www.montereybayaquarium.org/animals-the-ocean/animals-a-to-z/giant-pacific-octopus
    "Гигантский тихоокеанский осьминог умеет менять цвет и текстуру кожи.",
    # https://oceanservice.noaa.gov/facts/seahorse.html
    "У морских коньков икру вынашивает самец в специальной сумке.",
    # https://oceanservice.noaa.gov/facts/coral.html
    "Коралловые рифы строят крошечные животные — коралловые полипы.",
    "При сильном стрессе коралл может побелеть, потеряв живущие в нём водоросли.",
    # https://oceanservice.noaa.gov/facts/dolphin.html
    "У дельфинов могут быть крошечные волоски вокруг дыхала.",
    # https://repository.library.noaa.gov/view/noaa/52298/noaa_52298_DS1.pdf
    "У афалин есть индивидуальные свисты, по которым они узнают друг друга.",
    # https://www.montereybayaquarium.org/animals-the-ocean/animals-a-to-z/sea-otter
    "Каланы разбивают раковины камнем, лёжа на спине.",
    "Густой мех калана удерживает пузырьки воздуха и помогает ему сохранять тепло.",
    # https://www.montereybayaquarium.org/animals-the-ocean/animals-a-to-z/jellies
    "Медузы улавливают свет с помощью чувствительных органов по краю купола.",
    # Other animal research and museum collections
    # https://www.hu.gatech.edu/Lee/cubed-poops/
    "Помёт обыкновенного вомбата имеет форму кубиков.",
    # https://australian.museum/learn/species-identification/ask-an-expert/what-is-a-monotreme/
    "Утконос — млекопитающее, которое откладывает яйца.",
    "Утконос улавливает клювом слабые электрические сигналы мышц добычи.",
    "Ехидна откладывает яйцо прямо в сумку на животе.",
    # https://australian.museum/learn/animals/mammals/platypus/
    "Под водой утконос ищет добычу с закрытыми глазами и ушами.",
    # https://animals.sandiegozoo.org/animals/giraffe
    "У жирафа семь шейных позвонков, как у человека.",
    # https://animals.sandiegozoo.org/animals/flamingo
    "Розовый цвет оперения фламинго связан с пигментами в их пище.",
    # https://www.nhm.ac.uk/discover/axolotls-amphibians-that-never-grow-up.html
    "Аксолотль может отрастить потерянную лапу.",
    "Взрослый аксолотль сохраняет наружные жабры.",
    # NASA Science
    # https://science.nasa.gov/venus/venus-facts/
    "Венера делает оборот вокруг своей оси дольше, чем облетает Солнце.",
    "На Венере Солнце восходит на западе.",
    "На поверхности Венеры жарче, чем на Меркурии.",
    # https://science.nasa.gov/mars/facts/
    "На Марсе находится Олимп — крупнейший вулкан Солнечной системы.",
    "Солнечные сутки на Марсе называют солом.",
    # https://science.nasa.gov/jupiter/jupiter-facts/
    "Юпитер делает оборот вокруг своей оси примерно за 10 часов.",
    "Большое красное пятно Юпитера — гигантский шторм.",
    # https://science.nasa.gov/learn/basics-of-space-flight/chapter1-2/
    "Титан, спутник Сатурна, по диаметру больше Меркурия.",
    # https://science.nasa.gov/uranus/facts/
    "Уран вращается почти лёжа на боку.",
    "Среди имён спутников Урана есть имена персонажей Шекспира.",
    # https://science.nasa.gov/missions/webb/examining-ice-giants-with-nasas-webb-telescope/
    "Один год на Нептуне длится примерно 165 земных лет.",
    # https://science.nasa.gov/solar-system/moon/10-things-what-we-learn-about-earth-by-studying-the-moon/
    "Луна отдаляется от Земли примерно на 3,8 сантиметра в год.",
    # https://science.nasa.gov/earth/facts/
    "Свет от Солнца добирается до Земли примерно за 8 минут 20 секунд.",
    # https://science.nasa.gov/solar-system/solar-system-facts/
    "Солнечная система облетает центр Млечного Пути примерно за 230 миллионов лет.",
    # Weather, technology and design history
    # https://www.noaa.gov/jetstream/lightning/sound-of-thunder
    "Молния может нагреть окружающий воздух примерно до 30 тысяч градусов.",
    # https://www.noaa.gov/stories/how-do-snowflakes-form-science-behind-snow
    "Шестилучевая форма снежинок связана со строением кристаллов льда.",
    # https://www.nesdis.noaa.gov/about/k-12-education/optical-phenomena/what-causes-rainbow
    "Во второй дуге двойной радуги красная полоса находится снизу.",
    # https://www.cl.cam.ac.uk/coffee/qsf/timeline.html
    "Первая веб-камера помогала сотрудникам Кембриджа проверять, остался ли кофе.",
    # https://computerhistory.org/sri-mouse-mn052024/
    "У одного из первых прототипов компьютерной мыши корпус был деревянным.",
    # https://americanhistory.si.edu/collections/object/nmah_334663
    "В 1947 году инженеры приклеили к журналу мотылька, найденного внутри компьютера.",
    # https://www.si.edu/spotlight/printing-presses/braille-printers
    "Луи Брайль придумал свой точечный шрифт, когда учился в парижском институте.",
    # https://www.kew.org/plants/titan-arum
    "Титанический аморфофаллус пахнет падалью и этим привлекает опылителей.",
)

_archive = json.loads(Path(__file__).with_name("wiki_facts.json").read_text(encoding="utf-8"))
FACTS = CURATED_FACTS + tuple(text for text, _ in _archive["facts"])
