import datetime
import os
import json
from pdf_defang import sanitize_bytes, scan_bytes
from django.core.files.base import ContentFile

from django import forms
from django.apps import apps
from django.conf import settings as djangoSettings
from django.core import mail
from django.core.validators import FileExtensionValidator
from django.db import IntegrityError, models
from django.db.models import Value as V, Q, Case, When, Max, Sum, ExpressionWrapper, F, OuterRef, Subquery, Prefetch, Exists
from django.db.models.fields import BLANK_CHOICE_DASH
from django.db.models.functions import Concat, ExtractMinute, ExtractHour, Right, Coalesce, Cast, Substr, StrIndex, Lower, Substr, StrIndex
from django.forms import ValidationError
from django.urls import reverse
from django.utils.translation import gettext_lazy as _
from django.utils.safestring import mark_safe
from django.utils.functional import cached_property

from mytxs import consts
from mytxs import settings as mytxsSettings
from mytxs.fields import BitmapMultipleChoiceField, MyDateField, MyManyToManyField, MyTimeField
from mytxs.utils.formUtils import toolTip
from mytxs.utils.googleCalendar import updateGoogleCalendar
from mytxs.utils.modelCacheUtils import DbCacheModel, cacheQS, dbCache
from mytxs.utils.modelUtils import annotateInstance, bareAktiveDecorator, gjettStemmegruppe, orderKor, qBool, groupBy, getInstancesForKor, isStemmegruppeVervNavn, korLookup, stemmegruppeOrdering, strToModels, validateBruktIKode, validateM2MFieldEmpty, validateStartSlutt, vervInnehavelseAktiv, stemmegruppeVerv
from mytxs.utils.navBar import navBarNode
from mytxs.utils.utils import cropImage, getCord, getHalvårStart, getStemmegrupper


class LoggQuerySet(models.QuerySet):
    def getLoggForModelPK(self, model, pk):
        'Gets the most recent logg given a model (which may be a string or an actual model) and a pk'
        if type(model) == str:
            model = apps.get_model('mytxs', model)
        return Logg.objects.filter(model=model.__name__, instancePK=pk).order_by('-timeStamp').first()
    
    def getLoggFor(self, instance):
        'Gets the most recent logg corresponding to the instance'
        return self.getLoggForModelPK(type(instance), instance.pk)

    def getLoggLinkFor(self, instance):
        'get_absolute_url for the most recent logg correpsonding to the instance'
        if logg := self.getLoggFor(instance):
            return logg.get_absolute_url()


class Logg(models.Model):
    objects = LoggQuerySet.as_manager()
    timeStamp = models.DateTimeField(auto_now_add=True)

    kor = models.ForeignKey(
        'Kor',
        related_name='logger',
        on_delete=models.SET_NULL,
        null=True
    )

    author = models.ForeignKey(
        'Medlem',
        on_delete=models.SET_NULL,
        null=True,
        related_name='logger'
    )

    CREATE, UPDATE, DELETE = 1, 0, -1
    CHANGE_CHOICES = ((CREATE, 'Create'), (UPDATE, 'Update'), (DELETE, 'Delete'))
    change = models.SmallIntegerField(choices=CHANGE_CHOICES, null=False)
    
    model = models.CharField(
        max_length=50
    )
    'Dette er model.__name__'

    instancePK = models.PositiveIntegerField(
        null=False
    )

    value = models.JSONField(null=False)
    'Se to_dict i mytxs/signals/logSignals.py'

    strRep = models.CharField(null=False, max_length=255)
    'String representasjon av objektet loggen anngår, altså resultatet av str(obj)'

    def getModel(self):
        return apps.get_model('mytxs', self.model)

    def formatValue(self):
        '''
        Returne oversiktlig json representasjon av objektet, med <a> lenker
        satt inn der det e foreign keys til andre Logg objekt, slik at dette
        fint kan settes direkte inn i en <pre> tag.
        '''
        jsonRepresentation = json.dumps(self.value, indent=4)

        foreignKeyFields = list(filter(lambda field: isinstance(field, models.ForeignKey), self.getModel()._meta.get_fields()))

        lines = jsonRepresentation.split('\n')

        def getLineKey(line):
            return line.split(':')[0].strip().replace('"', '')

        for l in range(len(lines)):
            for foreignKeyField in foreignKeyFields:
                if foreignKeyField.name == getLineKey(lines[l]) and type(self.value[foreignKeyField.name]) == int:
                    relatedLogg = Logg.objects.filter(pk=self.value[foreignKeyField.name]).first()

                    lines[l] = lines[l].replace(f'{self.value[foreignKeyField.name]}', 
                        f'<a href={relatedLogg.get_absolute_url()}>{relatedLogg.strRep}</a>')

        jsonRepresentation = '\n'.join(lines)

        return mark_safe(jsonRepresentation)

    def getReverseRelated(self):
        'Returne en liste av logger som referere (1:1 eller n:1) til denne loggen'
        reverseForeignKeyRels = list(filter(lambda field: isinstance(field, models.ManyToOneRel), self.getModel()._meta.get_fields()))
        foreignKeyFields = list(map(lambda rel: rel.remote_field, reverseForeignKeyRels))
        
        qs = Logg.objects.none()

        for foreignKeyField in foreignKeyFields:
            qs |= Logg.objects.filter(
                Q(**{f'value__{foreignKeyField.name}': self.pk}),
                model=foreignKeyField.model.__name__,
            )

        return qs
    
    def getM2MRelated(self):
        'Skaffe alle m2m logger for denne loggen'
        return groupBy(self.forwardM2Ms.all() | self.backwardM2Ms.all(), 'm2mName')

    def getActual(self):
        'Get the object this Logg is a log of, if it exists'
        return self.getModel().objects.filter(pk=self.instancePK).first()
    
    def getActualUrl(self):
        'get_absolute_url for the object this Logg is a log of, if it exists'
        if actual := self.getActual():
            if hasattr(actual, 'get_absolute_url'):
                return actual.get_absolute_url()

    def nextLogg(self):
        return Logg.objects.filter(
            model=self.model,
            instancePK=self.instancePK,
            timeStamp__gt=self.timeStamp
        ).order_by('timeStamp').first()
    
    def lastLogg(self):
        return Logg.objects.filter(
            model=self.model,
            instancePK=self.instancePK,
            timeStamp__lt=self.timeStamp
        ).order_by('-timeStamp').first()

    def get_absolute_url(self):
        return reverse('logg', args=[self.pk])

    def __str__(self):
        return f'{self.model}{"-*+"[self.change+1]} {self.strRep}'

    class Meta:
        ordering = ['-timeStamp', '-pk']
        verbose_name_plural = 'logger'


class LoggM2M(models.Model):
    timeStamp = models.DateTimeField(auto_now_add=True)

    m2mName = models.CharField(
        max_length=50
    )
    'A string containing the m2m source model name and the m2m field name separated by an underscore'

    author = models.ForeignKey(
        'Medlem',
        on_delete=models.SET_NULL,
        null=True,
        related_name='M2Mlogger'
    )

    fromLogg = models.ForeignKey(
        Logg,
        on_delete=models.CASCADE,
        null=False,
        related_name='forwardM2Ms'
    )

    toLogg = models.ForeignKey(
        Logg,
        on_delete=models.CASCADE,
        null=False,
        related_name='backwardM2Ms'
    )

    CREATE, DELETE = 1, -1
    CHANGE_CHOICES = ((CREATE, 'Create'), (DELETE, 'Delete'))
    change = models.SmallIntegerField(choices=CHANGE_CHOICES, null=False)

    def correspondingM2M(self, forward=True):
        'Gets the corresponding create or delete M2M'
        if self.change == LoggM2M.CREATE:
            return LoggM2M.objects.filter(
                fromLogg__instancePK=self.fromLogg.instancePK,
                toLogg__instancePK=self.toLogg.instancePK,
                m2mName=self.m2mName,
                change=LoggM2M.DELETE,
                timeStamp__gt=self.timeStamp
            ).order_by(
                'timeStamp'
            ).first()
        else:
            return LoggM2M.objects.filter(
                fromLogg__instancePK=self.fromLogg.instancePK,
                toLogg__instancePK=self.toLogg.instancePK,
                m2mName=self.m2mName,
                change=LoggM2M.CREATE,
                timeStamp__lt=self.timeStamp
            ).order_by(
                '-timeStamp'
            ).first()

    def __str__(self):
        return f'{self.m2mName}{"-_+"[self.change+1]} {self.fromLogg.strRep} <-> {self.toLogg.strRep}'

    class Meta:
        ordering = ['-timeStamp', '-pk']


class MedlemQuerySet(models.QuerySet):
    def annotateFulltNavn(self):
        'Annotate deres navn med korrekt mellomrom som "fulltNavn", viktig for søk på medlemmer'
        return self.annotate(
            fulltNavn=Case(
                When(
                    mellomnavn='',
                    then=Concat('fornavn', V(' '), 'etternavn')
                ),
                default=Concat('fornavn', V(' '), 'mellomnavn', V(' '), 'etternavn')
            )
        )

    def annotateKarantenekor(self, kor=None, storkor=False):
        '''
        Annotate året de hadde sitt første stemmegruppe eller dirr verv. 
        Gi kor argumentet for å spesifiser kor, eller gi storkor for å bruk storkor. 
        '''
        return self.annotate(karantenekor=Subquery(
            VervInnehavelse.objects.filter(
                stemmegruppeVerv('verv', includeDirr=True),
                (korLookup(kor, 'verv__kor') if kor else qBool(True)),
                (Q(verv__kor__navn__in=consts.bareStorkorNavn) if storkor else qBool(True)),
                medlem=OuterRef('pk')
            ).order_by('start__year').values('start__year')[:1]
        ))

    def annotateKor(self, annotationNavn='korNavn', korAlternativ=consts.bareStorkorNavn, aktiv=False, dato=None):
        '''
        Annotater korNavn som det tidligste koret av korAlternativ, bare aktive kor dersom aktiv=True.
        I utgangspunktet annotater dette storkoret til vedkommende. 
        '''
        return self.annotate(
            **{annotationNavn: Subquery(
                VervInnehavelse.objects.filter(
                    stemmegruppeVerv(includeDirr=True),
                    vervInnehavelseAktiv('', dato=dato) if aktiv or dato else qBool(True),
                    verv__kor__navn__in=korAlternativ,
                    medlem=OuterRef('pk')
                ).order_by('start').values('verv__kor__navn')[:1]
            )}
        )

    def annotateStemmegruppe(self, kor=None, includeUkjent=False, understemmegruppe=False, includeDirr=False, pkPath='pk', dato=None):
        '''
        Annotate navnet på stemmegruppen medlemmet har i koret. 
        Om includeDirr er False og querysettet inneholder dirra, annotates None på dirrigenten. 
        '''
        return self.annotate(
            stemmegruppe=Subquery(
                VervInnehavelse.objects.filter(
                    vervInnehavelseAktiv('', dato=dato),
                    stemmegruppeVerv(includeUkjentStemmegruppe=includeUkjent, includeDirr=includeDirr),
                    korLookup(kor, 'verv__kor') if kor else qBool(True),
                    medlem=OuterRef(pkPath)
                ).values('verv__navn')[:1]
            )
        ).annotate(
            stemmegruppe=Case(
                When(
                    stemmegruppe__in=[None, 'ukjentStemmegruppe', 'Dirigent'],
                    then='stemmegruppe'
                ),
                default=Right('stemmegruppe', 3 if understemmegruppe else 2)
            )
        )

    def annotatePublic(self, overrideVisible=False):
        'Annotate public__[personinfo], og fylle det inn basert på ka som e sjekkheftesynlig'
        conditionDict = {}
        valueDict = {}
        for i, option in enumerate(consts.sjekkhefteSynligOptions):
            conditionDict[f'public__{option}'] = Cast(F('innstillinger__sjekkhefteSynlig'), models.IntegerField()).bitand(2**i)

            valueDict[f'public__{option}'] = Case(
                When(
                    Q(**{f'public__{option}__gt': 0}) | qBool(overrideVisible),
                    then=F(option)
                ),
                default=V(None)
            )
        
        return self.annotate(**conditionDict).annotate(**valueDict)

    def sjekkheftePrefetch(self, kor, dato=None):
        'Prefetch all dataen vi skal ha i det koret. Om Kor er None prefetches ingenting.'
        if dato == None:
            dato = datetime.date.today()

        return self.prefetch_related(
            Prefetch('vervInnehavelser', queryset=VervInnehavelse.objects.none() if kor == None else VervInnehavelse.objects.filter(
                vervInnehavelseAktiv('', dato=dato),
                ~stemmegruppeVerv(includeDirr=True),
                verv__kor__navn__in=[kor.navn, consts.Kor.Sangern] if kor.navn in consts.bareStorkorNavn else [kor.navn]
            ).prefetch_related('verv__kor')),
            Prefetch('dekorasjonInnehavelser', queryset=DekorasjonInnehavelse.objects.none() if kor == None else DekorasjonInnehavelse.objects.filter(
                ~Exists(DekorasjonInnehavelse.objects.filter(
                    Q(dekorasjon__overvalør__dekorasjonInnehavelser__start__lte=dato),
                    pk=OuterRef('pk'),
                    dekorasjon__overvalør__dekorasjonInnehavelser__medlem__pk=OuterRef('medlem__pk'),
                )),
                Q(start__lte=dato),
                dekorasjon__kor__navn__in=[kor.navn, consts.Kor.Sangern] if kor.navn in consts.bareStorkorNavn else [kor.navn]
            ).prefetch_related('dekorasjon__kor')),
        )

    def annotatePermisjon(self, kor, dato=None):
        return self.annotate(
            permisjon=Exists(VervInnehavelse.objects.filter(
                vervInnehavelseAktiv('', dato=dato),
                korLookup(kor, 'verv__kor'),
                verv__navn='Permisjon',
                medlem=OuterRef('pk')
            ))
        )

    def annotateSluttetDato(self, kor):
        return self.annotate(
            sluttet=VervInnehavelse.objects.filter(
                stemmegruppeVerv(includeDirr=True),
                korLookup(kor, 'verv__kor'),
                medlem=OuterRef('pk')
            ).order_by('-start').values('slutt')[:1]
        )

    def annotateFravær(self, kor, heleSemesteret=False):
        'Annotater umeldtFravær, ugyldigFravær, gyldigFravær og hendelseVarighet'
        def getDateTime(fieldName, backupDateFieldName=None):
            'Kombinere og returne separate Date og Time felt til ett DateTime felt'
            return ExpressionWrapper(
                (Coalesce(f'{fieldName}Date', f'{backupDateFieldName}Date') if backupDateFieldName else F(f'{fieldName}Date')) + 
                F(f'{fieldName}Time'),
                output_field=models.DateTimeField()
            )

        hendelseVarighet = ExpressionWrapper(
            ExtractMinute(getDateTime('oppmøter__hendelse__slutt', backupDateFieldName='oppmøter__hendelse__start') - getDateTime('oppmøter__hendelse__start')) + 
            ExtractHour(getDateTime('oppmøter__hendelse__slutt', backupDateFieldName='oppmøter__hendelse__start') - getDateTime('oppmøter__hendelse__start')) * 60,
            output_field=models.IntegerField()
        )

        today = datetime.date.today()

        filterQ = Q(
            Q(oppmøter__hendelse__startDate__month__gte=7) if today.month >= 7 else Q(oppmøter__hendelse__startDate__month__lt=7),
            korLookup(kor, 'oppmøter__hendelse__kor'),
            oppmøter__hendelse__startDate__year=today.year,
            oppmøter__hendelse__kategori=Hendelse.OBLIG
        )

        filterQWithPast = Q(filterQ, oppmøter__hendelse__startDate__lt=datetime.date.today())

        return self.annotate(
            umeldtFravær = Sum('oppmøter__fravær', default=0, filter=Q(filterQWithPast, ~Q(oppmøter__gyldig=Oppmøte.GYLDIG),  Q(oppmøter__melding=''))) + 
                Sum(hendelseVarighet, default=0, filter=Q(filterQWithPast, ~Q(oppmøter__gyldig=Oppmøte.GYLDIG), Q(oppmøter__melding=''), oppmøter__fravær=None)),
            ugyldigFravær = Sum('oppmøter__fravær', default=0, filter=Q(filterQWithPast, ~Q(oppmøter__gyldig=Oppmøte.GYLDIG), ~Q(oppmøter__melding=''))) + 
                Sum(hendelseVarighet, default=0, filter=Q(filterQWithPast, ~Q(oppmøter__gyldig=Oppmøte.GYLDIG), ~Q(oppmøter__melding=''), oppmøter__fravær=None)),
            gyldigFravær = Sum('oppmøter__fravær', default=0, filter=Q(filterQWithPast, oppmøter__gyldig=Oppmøte.GYLDIG)) + 
                Sum(hendelseVarighet, default=0, filter=Q(filterQWithPast, oppmøter__gyldig=Oppmøte.GYLDIG, oppmøter__fravær=None)),
            hendelseVarighet = Sum(hendelseVarighet, default=0, filter=filterQ if heleSemesteret else filterQWithPast)
        )


class Medlem(DbCacheModel):
    objects = MedlemQuerySet.as_manager()

    user = models.OneToOneField(
        djangoSettings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='medlem',
        blank=True
    )
    innlogginger = models.PositiveIntegerField(null=False, default=0, editable=False)

    fornavn = models.CharField(max_length = 50, default='Autogenerert')
    mellomnavn = models.CharField(max_length = 50, default='', blank=True)
    etternavn = models.CharField(max_length = 50, default='Testbruker')

    @property
    def navn(self):
        'Returne navnet med korrekt mellomrom'
        if self.mellomnavn:
            return f'{self.fornavn} {self.mellomnavn} {self.etternavn}'
        else:
            return f'{self.fornavn} {self.etternavn}'

    gammeltMedlemsnummer = models.CharField(max_length=9, default='', blank=True, verbose_name='Gammelt medlemsnummer')
    'Formatet for dette er "TSS123456" eller "TKS123456"'

    # Følgende fields er bundet av GDPR, vi må ha godkjennelse fra medlemmet for å lagre de. 
    fødselsdato = MyDateField(null=True, blank=True)
    epost = models.EmailField(max_length=100, blank=True)
    tlf = models.CharField(max_length=20, default='', blank=True)
    studieEllerJobb = models.CharField(max_length=100, blank=True, verbose_name='Studie eller jobb')
    emnekoder = models.CharField(blank=True)
    boAdresse = models.CharField(max_length=100, blank=True, verbose_name='Bo adresse')
    foreldreAdresse = models.CharField(max_length=100, blank=True, verbose_name='Foreldre adresse')

    @dbCache(paths=['.boAdresse'])
    def boAdresseCord(self):
        if self.boAdresse:
            return getCord(self.boAdresse)

    @dbCache(paths=['.foreldreAdresse'])
    def foreldreAdresseCord(self):
        if self.foreldreAdresse:
            return getCord(self.foreldreAdresse)

    sjekkhefteSynlig = BitmapMultipleChoiceField(choicesList=consts.sjekkhefteSynligOptions, verbose_name='Synlig i sjekkheftet', editable=False)
    matpreferanse = BitmapMultipleChoiceField(choicesList=consts.matpreferanseOptions)

    def bildeUploadTo(instance, fileName):
        return os.path.join('sjekkhefteBilder/', f'{instance.pk}.{fileName.split(".")[-1]}')

    bilde = models.ImageField(upload_to=bildeUploadTo, null=True, blank=True)

    VÅRBREV_FYSISK, VÅRBREV_DIGITALT, VÅRBREV_IKKE = True, None, False
    VÅRBREV_CHOICES = ((VÅRBREV_FYSISK, 'Ønsker fysisk vårbrev'), (VÅRBREV_DIGITALT, 'Ønsker digitalt vårbrev'), (VÅRBREV_IKKE, 'Ønsker ikke vårbrev'))
    ønskerVårbrev = models.BooleanField(null=True, blank=True, verbose_name='Ønsker vårbrev', choices=VÅRBREV_CHOICES, default=VÅRBREV_IKKE)
    død = models.BooleanField(default=False)
    notis = models.TextField(blank=True)

    innstillinger = models.JSONField(null=False, default=dict, editable=False)
    'For å lagre ting som endrer hvordan brukeren ser siden, f.eks. tversAvKor, disableTilganger osv'

    overførtData = models.BooleanField(default=False, editable=False)

    @dbCache(paths=['vervInnehavelser.'])
    def storkorNavn(self):
        annotateInstance(self, lambda qs: qs.annotateKor())
        return self.korNavn

    @cached_property
    def aktiveKor(self):
        'Returne kor medlemmet er aktiv i, sortert med storkor først. Ignorerer permisjon.'
        return cacheQS(Kor.objects.filter(
            stemmegruppeVerv(includeDirr=True),
            vervInnehavelseAktiv('verv__vervInnehavelser'),
            verv__vervInnehavelser__medlem=self
        ).orderKor(), props=['navn'])

    def getHendelser(self, korNavn):
        'Returne et queryset av hendelsan dette medlemmet har i den kor-kalenderen (Sangern hendelser havner i storkor kalender)'
        korStart = self.vervInnehavelser.filter(
            stemmegruppeVerv(includeDirr=True),
            verv__kor__navn=korNavn
        ).order_by('start').first().start

        return Hendelse.objects.filter(
            # For storkor skaffe vi hendelsa for dem og Sangern, for småkor skaffe vi bare det korets hendelsa. 
            qBool(korNavn in consts.bareStorkorNavn, trueOption=Q(kor__navn__in=[korNavn, consts.Kor.Sangern]), falseOption=Q(kor__navn=korNavn)),
            # For undergruppe hendelsa må man vær invitert for å få det opp
            ~Q(kategori=Hendelse.UNDERGRUPPE) | Q(oppmøter__medlem=self),
            startDate__gte=korStart
        ).distinct()

    @property
    def faktiskeTilganger(self):
        'Returne aktive bruktIKode tilganger, til bruk i addOptionForm som trenger å vite hvilke tilganger du har før innstillinger filtrering'
        return Tilgang.objects.filter(vervInnehavelseAktiv('verv__vervInnehavelser', utvidetStart=datetime.timedelta(days=60), utvidetSlutt=datetime.timedelta(days=30)), verv__vervInnehavelser__medlem=self, bruktIKode=True).distinct()

    @cached_property
    def tilganger(self):
        'Returne aktive tilganger etter å ha filtrert på innstillinger'
        if self.innstillinger.get('disableTilganger', False):
            return Tilgang.objects.none()
        
        if self.user.is_superuser:
            tilganger = Tilgang.objects.filter(
                Q(navn__in=self.innstillinger.get('adminTilganger', [])),
                Q(kor__navn__in=self.innstillinger.get('adminTilgangerKor', []))
            )
        else:
            tilganger = self.faktiskeTilganger
        
        if not self.innstillinger.get('tversAvKor', False):
            tilganger = tilganger.exclude(navn=consts.Tilgang.tversAvKor)
        return cacheQS(tilganger.select_related('kor'), props=['navn', 'kor', 'kor__navn'])
    
    @cached_property
    def navBar(self):
        '''
        Dette returne en dict som rekursivt inneheld flere dicts eller True basert på tilganger. Dette ugjør dermed
        hvilke sider i navbar medlemmet får opp, samt hvilke undersider medlemmet får opp. 

        For å sjekke om brukeren har tilgang til en side bruker vi medlem.navBar.[sidenavn] i template eller 
        medlem.navBar.get(sidenavn) i python. Løvnodene er True slik at tilgang til siden skal funke likt med og uten 
        subpages. Om det er ryddigere kan en løvnode settes til False. Den filtreres da bort før vi returne. 
        
        Veldig viktig at dette ikke returne noko som inneheld querysets, for da vil vi hitte databasen veldig mange ganger!
        Dette e også en av få deler av kodebasen som faktisk kjører på alle sider, så fint å optimaliser denne koden 
        så my som mulig mtp databaseoppslag. 
        '''
        sider = navBarNode(inURL=False, isPage=False)

        # Sjekkheftet
        sjekkheftet = navBarNode(sider, 'sjekkheftet', isPage=False)
        if self.storkorNavn() == consts.Kor.TKS:
            sjekkhefteRekkefølge = consts.bareKorNavnTKSRekkefølge
        else:
            sjekkhefteRekkefølge = consts.bareKorNavn
        sjekkheftet.addChildren(*sjekkhefteRekkefølge[:2])

        # Alle tiders småkorist skal få opp småkoret i sjekkheftet
        if småkor := Kor.objects.filter(
            stemmegruppeVerv(includeDirr=True),
            verv__vervInnehavelser__medlem=self,
            navn__in=consts.alleKorNavn[2:5]
        ).values_list('navn', flat=True):
            sjekkheftet.addChildren(*småkor)
        sjekkheftet.addChildren(consts.Kor.Sangern, isPage=False)

        # Sjekkheftet undergrupper
        for sjekkhefteSide in Tilgang.objects.filter(
            sjekkheftetSynlig=True, 
            kor__navn__in=sjekkheftet.children.keys()
        ).values('navn', 'kor__navn'):
            navBarNode(sider['sjekkheftet', sjekkhefteSide['kor__navn']], sjekkhefteSide['navn'])
        sjekkheftet.addChildren('søk', 'kart', 'jubileum', 'sjekkhefTest', 'fellesEmner')

        # Semesterplan
        navBarNode(sider, 'semesterplan', isPage=False)
        for kor in self.aktiveKor.values_list('navn', flat=True):
            navBarNode(sider['semesterplan'], kor)

        # Notearkiv
        navBarNode(sider, 'notearkiv', isPage=False)
        for kor in orderKor( # Å gjør denne spørringen på den direkte måten tok 6 sek i prod, på hvert eneste request. 
            Kor.objects.filter(
                stemmegruppeVerv(includeDirr=True),
                verv__vervInnehavelser__medlem=self
            ).values_list('navn', flat=True),
            Kor.objects.filter(
                dekorasjoner__navn=consts.innbudtMedlemDekorasjonNavn,
                dekorasjoner__dekorasjonInnehavelser__medlem=self
            ).values_list('navn', flat=True),
        ):
            navBarNode(sider['notearkiv'], kor, isPage=False)
            navBarNode(sider['notearkiv'][kor], 'repertoar', defaultParameters=f'?år={datetime.date.today().year}')
            navBarNode(sider['notearkiv'][kor], 'søk')
            for synligRepertoar in Repertoar.objects.filter(kor__navn=kor, synlig=True).values_list('navn', flat=True):
                navBarNode(sider['notearkiv'][kor], synligRepertoar)

        #Lenker
        if self.aktiveKor.exists() or self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.lenke]).exists():
            navBarNode(sider, 'lenker')

        # Vrangstrupen
        # TODO: Gjerne få dette inn i dbCache når vi er sikker på at den fungerer med bedre tester.
        # Pr nå er dette en ekstra spørring for ethvert request, litt irriterende. 
        if self.dekorasjonInnehavelser.filter(dekorasjon__navn='Ridder', dekorasjon__bruktIKode=True, dekorasjon__kor__navn=consts.Kor.TSS):
            navBarNode(sider, 'vrangstrupen')

        # Herunder er admin sidene
        admin = navBarNode(sider, 'admin', inURL=False, isPage=False)

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.medlemsdata, consts.Tilgang.vervInnehavelse, consts.Tilgang.dekorasjonInnehavelse, consts.Tilgang.turne, consts.Tilgang.sjekkhefteBilde]).exists():
            navBarNode(admin, 'medlem')

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.semesterplan, consts.Tilgang.fravær]).exists():
            navBarNode(admin, 'hendelse', defaultParameters=f'?start={datetime.date.today()}')

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.fravær]).exists():
            fravær = navBarNode(admin, 'fravær', isPage=False)
            navBarNode(fravær, 'søknader', defaultParameters='?gyldig=None&harMelding=on')

            fraværOversikt = navBarNode(fravær, 'oversikt', isPage=False)
            fraværStatistikk = navBarNode(fravær, 'statistikk', isPage=False)
            if korMedFraværTilgang := Kor.objects.filter(tilganger__in=self.tilganger.filter(navn=consts.Tilgang.fravær)).values_list('navn', flat=True):
                fraværOversikt.addChildren(*korMedFraværTilgang)
                fraværStatistikk.addChildren(*korMedFraværTilgang)

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.vervInnehavelse, consts.Tilgang.verv, consts.Tilgang.tilgang]).exists():
            navBarNode(admin, 'verv', defaultParameters='?sistAktiv=1')

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.dekorasjonInnehavelse, consts.Tilgang.dekorasjon]).exists():
            navBarNode(admin, 'dekorasjon')

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.tilgang]).exists():
            navBarNode(admin, 'tilgang')
            navBarNode(admin['tilgang'], 'oversikt')

        if self.tilganger.filter(navn__in=[consts.Tilgang.tversAvKor, consts.Tilgang.turne]).exists():
            navBarNode(admin, 'turne')

        if self.tilganger.filter(navn__in=[consts.Tilgang.eksport]).exists():
            navBarNode(admin, 'eksport', isPage=False)
            for tilgang in self.tilganger.filter(navn__in=[consts.Tilgang.eksport]):
                navBarNode(admin['eksport'], tilgang.kor.navn)
        
        if self.tilganger.filter(navn__in=[consts.Tilgang.notearkiv]).exists():
            navBarNode(admin, 'repertoar')
            navBarNode(admin, 'sang')

        if self.tilganger.filter(navn__in=consts.modelTilTilgangNavn.values()).exists():
            navBarNode(admin, 'logg')

        sider.generateURLs()

        return sider

    def harRedigerTilgang(self, instance):
        '''
        Returne om medlemmet har tilgang til å redigere instansen, både for instances i databasen og ikkje.
        Ikke i databasen e f.eks. når vi har et inlineformset som allerede har satt kor på objektet vi kan create. 
        '''
        if instance.pk:
            # Dersom instansen finnes i databasen
            return self.redigerTilgangQueryset(type(instance)).contains(instance)
        
        if kor := instance.kor:
            # Dersom den ikke finnes, men den vet hvilket kor den havner i
            return Kor.objects.filter(tilganger__in=self.tilganger.filter(navn=consts.modelTilTilgangNavn[type(instance).__name__])).contains(kor)

        # Ellers, return om vi har noen tilgang til den typen objekt
        return self.tilganger.filter(navn=consts.modelTilTilgangNavn[type(instance).__name__]).exists()

    @bareAktiveDecorator
    def redigerTilgangQueryset(self, model, resModel=None, fieldType=None):
        '''
        Returne et queryset av objekter vi har tilgang til å redigere. 
        
        resModel brukes for å si at vi ønske å få instances fra resModel istedet, fortsatt for kor 
        som vi har tilgang til å endre på model. Brukes for å sjekke hvilke relaterte objekter vi kan 
        velge i ModelChoiceField.

        FieldType e enten ModelChoiceField eller ModelMultipleChoiceField, og brukes for å håndter at vi har
        tilgang til ting på tvers av kor når model og resModel stemme. Uten tversAvKor endrer dette ingenting. 
        '''

        # Sett resModel om ikke satt
        if not resModel:
            resModel = model
        
        # Dersom vi prøve å skaff relatert queryset, håndter tversAvKor
        elif self.tilganger.filter(navn=consts.Tilgang.tversAvKor).exists() and model != resModel and (
            # For ModelChoiceField: Sjekk at resModel ikke er modellen som model.kor avhenger av
            # Tenk vervInnehavelse: Med tversAvKor tilgangen skal vi få tilgang til alle medlememr, men ikke alle verv.
            # F.eks. i newForm vil vi få mulighet til å opprette ting på alle kor dersom vi ikke har med default get 'Kor'
            (fieldType == forms.ModelChoiceField and consts.korAvhengerAv.get(model.__name__, 'Kor') != resModel.__name__) or 
            # For ModelMultipleChoiceField: Bare sjekk at det e et ModelMultipleChoiceField. Om vi bruke redigerTilgangQueryset
            # rett model alltid være modellen den som styrer tilgangen på feltet, og om resModel ikke erlik den kan den anntas
            # å være den andre siden. 
            (fieldType == forms.ModelMultipleChoiceField)
        ):
            return resModel.objects.all()

        # Medlem er komplisert fordi medlem ikke har et enkelt forhold til kor. 
        if model == Medlem:
            # Skaff medlemmer i koret du har tilgangen
            medlemmer = getInstancesForKor(resModel, Kor.objects.filter(tilganger__in=self.tilganger.filter(navn=consts.Tilgang.medlemsdata)))
            
            # Dersom du har tversAvKor, hiv på alle medlemmer uten kor
            if resModel == Medlem and self.tilganger.filter(navn=consts.Tilgang.tversAvKor).exists():
                medlemmer |= Medlem.objects.exclude(
                    stemmegruppeVerv('vervInnehavelser__verv', includeDirr=True)
                )

            return medlemmer

        # For alle andre modeller, bare skaff objektene for modellen og koret du evt har tilgangen. 
        korForTilganger = Kor.objects.filter(Q(tilganger__in=self.tilganger.filter(navn=consts.modelTilTilgangNavn[model.__name__])))

        # Håndter objekt på tvers av storkor, dersom dette er en TXS model
        # TODO: Sjå meir på dette, e må forstå det!
        if (resModel.__name__ in consts.TXSModelNames or \
            (resModel == Kor and model.__name__ in consts.TXSModelNames)) and \
                korForTilganger.filter(navn__in=consts.bareStorkorNavn).exists():
            korForTilganger = Kor.objects.filter(
                Q(navn=consts.Kor.TXS) | Q(
                    ~Q(navn__in=consts.bareStorkorNavn),
                    pk__in=korForTilganger
                )
            )

        returnQueryset = getInstancesForKor(resModel, korForTilganger)

        # Exclude Verv og VervInnehavelser som gir tilganger som medlemmet ikke har, dersom medlemmet ikke har tilgang tilgangen 
        # i koret til vervet. Dette hindre at noen med vervInnehavelse tilgangen kan gjøre seg selv til Formann og gå løs på 
        # medlemsregisteret, men fungere også for alle verv som gir tilganger man ikkje selv har. 
        
        if model in [Verv, VervInnehavelse] and resModel in [Verv, VervInnehavelse]:
            if resModel == Verv:
                return returnQueryset.exclude(
                    ~Q(kor__tilganger__in=self.tilganger.filter(navn=consts.Tilgang.tilgang)),
                    tilganger__in=Tilgang.objects.exclude(pk__in=self.tilganger).filter(bruktIKode=True),
                )
            if resModel == VervInnehavelse:
                return returnQueryset.exclude(
                    ~Q(verv__kor__tilganger__in=self.tilganger.filter(navn=consts.Tilgang.tilgang)),
                    verv__tilganger__in=Tilgang.objects.exclude(pk__in=self.tilganger).filter(bruktIKode=True), 
                )

        return returnQueryset
    
    def harSideTilgang(self, instance):
        'Returne en boolean som sie om man har tilgang til denne siden'
        return self.sideTilgangQueryset(type(instance)).contains(instance)

    @bareAktiveDecorator
    def sideTilgangQueryset(self, model):
        '''
        Returne queryset av objekt der vi har tilgang til noe på den tilsvarende siden.
        Dette slår altså sammen logikken for 
        1. Hva som kommer opp i lister
        2. Hvilke sider man har tilgang til, og herunder hvilke logger man har tilgang til
        '''

        # Om du har tversAvKor sie vi at du har sidetilgang til alle objekt. Det e en overforenkling som unødvendig også 
        # gir sideTilgang til f.eks. andre kor sine tilgang sider, men det gjør at denne koden bli ekstremt my enklar.
        # Alternativt hadd vi måtta skrevet "Om du har tversAvKor tilgangen i samme kor som en tilgang til en relasjon
        # til andre objekt, har du tilgang til alle andre slike objekter.", som e veldig vanskelig å uttrykke godt. Vi kan prøv å 
        # fiks dette i framtiden om vi orke og ser behov for det. E gjør ikke det no. 

        # Dette gjør også at de eneste som kan styre med folk som ikke har kor er korlederne, som virke fair. 
        if self.tilganger.filter(navn=consts.Tilgang.tversAvKor).exists() and model in [Medlem, Verv]:
            return model.objects.all()
        
        # For Logg sjekke vi bare om du har tilgang til modellen og koret loggen refererer til
        if model == Logg:
            loggs = Logg.objects.none()
            for loggedModel in strToModels(consts.loggedModelNames):
                loggs |= Logg.objects.filter(
                    Q(model=loggedModel.__name__, instancePK__in=self.redigerTilgangQueryset(loggedModel).values_list('id', flat=True)) | 
                    Q(model=None)
                )
            return loggs

        # Du har tilgang til sider (som medlem) der du kan endre et relatert form (som vervInnehavelse, dekorasjonInnehavelse eller turneer). 
        # Dette kunna vi åpenbart automatisert meir, men e like slik det e no. Med full automatisering med modelUtils.getAllRelatedModels 
        # hadd f.eks. folk med tilgang til oppmøter hatt tilgang til alle medlemmer, som ikkje stemme overrens med siden. 
        # Det er trygt å returne dette siden det alltid vil være likt redigerTilgangQueryset eller større (trur e)
        for sourceModel, relatedModel in consts.modelWithRelated.items():
            if (
                (model.__name__ == sourceModel) and \
                (relatedTilgang := [consts.modelTilTilgangNavn[m] for m in relatedModel]) and \
                (relaterteTilganger := self.tilganger.filter(navn__in=relatedTilgang))
            ):
                return getInstancesForKor(model, Kor.objects.filter(tilganger__in=relaterteTilganger)) | self.redigerTilgangQueryset(model)

        if model == Medlem and (sjekkhefteBildeTilgang := self.tilganger.filter(navn=consts.Tilgang.sjekkhefteBilde)):
            # Håndter sjekkhefteBilde tilgangen
            return self.redigerTilgangQueryset(model) | Medlem.objects.filter(
                vervInnehavelseAktiv(),
                stemmegruppeVerv('vervInnehavelser__verv', includeDirr=True),
                vervInnehavelser__verv__kor__tilganger__in=sjekkhefteBildeTilgang
            )

        # Forøverig, return de sidene der du kan redigere sidens instans
        return self.redigerTilgangQueryset(model)

    @property
    def kor(self):
        annotateInstance(self, MedlemQuerySet.annotateKor)
        return Kor.objects.get(navn=self.korNavn) if self.korNavn else None
    
    def get_absolute_url(self):
        return reverse('medlem', args=[self.pk])
    
    @dbCache(paths=['vervInnehavelser.'])
    def __str__(self):
        if self.pk:
            # Det som allerede e annotata kan vær feil no, så gjør det på nytt!
            annotateInstance(self, MedlemQuerySet.annotateKor)
            annotateInstance(self, MedlemQuerySet.annotateKarantenekor, storkor=True)
            if self.korNavn:
                return f'{self.navn} {self.korNavn} ' + 'K' + (str(self.karantenekor)[-2:] if self.karantenekor >= 2000 else str(self.karantenekor))
        return self.navn
    
    class Meta:
        ordering = ['fornavn', 'mellomnavn', 'etternavn', '-pk']
        verbose_name_plural = 'medlemmer'

    def clean(self, *args, **kwargs): 
        for emne in self.emnekoder.split():
            emne = emne.strip(',').replace('-', '')
            if (emne != '' and not emne.isalnum()) or len(emne) > 10:
                raise ValidationError(
                    _('Ugyldig emnekode! Husk at emnekoder kun inneholder opptil 10 bokstaver og tall, og separer emnekodene med mellomrom.'),
                    code='ugyldigEmnekode'
                )
    
    def save(self, *args, **kwargs):
        self.clean()

        # Crop bildet om det har endret seg
        if self.pk and self.bilde and self.bilde != Medlem.objects.get(pk=self.pk).bilde:
            self.bilde = cropImage(self.bilde, self.bilde.name, 270, 330)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        validateM2MFieldEmpty(self, 'turneer')
        super().delete(*args, **kwargs)


class KorQuerySet(models.QuerySet):
    def orderKor(self, tksRekkefølge=False):
        'Sorter kor på storkor først og deretter på kjønnsfordeling'
        return self.order_by(Case(
            *[When(navn=kor, then=i) for i, kor in 
                (enumerate(consts.bareKorNavn if not tksRekkefølge else consts.bareKorNavnTKSRekkefølge))
            ]
        ))


class Kor(models.Model):
    objects = KorQuerySet.as_manager()

    navn = models.CharField(max_length=10)
    tittel = models.CharField(max_length=50)
    stemmefordeling = models.CharField(choices=[(sf, sf) for sf in ['SA', 'TB', 'SATB', '']], default='', blank=True)

    def stemmegrupper(self, lengde=2, ekstraDybde=0):
        'Skaffe stemmegruppan til koret (strings) opp til ønsket lengde'
        if self.navn not in consts.bareKorNavn:
            return []
        return getStemmegrupper(self.stemmefordeling, lengde, ekstraDybde)

    # Dropper å drive med strRep her, blir bare overhead for ingen fortjeneste
    def __str__(self):
        return self.navn
    
    class Meta:
        verbose_name_plural = 'kor'


class Verv(DbCacheModel):
    navn = models.CharField(max_length=50)

    kor = models.ForeignKey(
        Kor,
        related_name='verv',
        on_delete=models.DO_NOTHING,
        null=True
    )

    bruktIKode = models.BooleanField(
        default=False,
        editable=False,
        help_text=toolTip('Hvorvidt vervet er brukt i kode og følgelig ikke kan endres på av brukere.'),
        verbose_name='Brukt i kode'
    )

    @cached_property
    def stemmegruppeVerv(self):
        return isStemmegruppeVervNavn(self.navn)

    @dbCache(runOnNone=True)
    def get_absolute_url(self):
        return reverse('verv', args=[self.kor.navn, self.navn])

    @dbCache
    def __str__(self):
        return f'{self.navn}({self.kor.navn})'
    
    class Meta:
        unique_together = ('navn', 'kor')
        ordering = ['kor', stemmegruppeOrdering(), 'navn']
        verbose_name_plural = 'verv'

    def clean(self, *args, **kwargs):
        validateBruktIKode(self)
    
    def delete(self, *args, **kwargs):
        validateM2MFieldEmpty(self, 'tilganger')
        super().delete(*args, **kwargs)


class VervInnehavelse(DbCacheModel):
    medlem = models.ForeignKey(
        Medlem,
        on_delete=models.PROTECT,
        null=False,
        related_name='vervInnehavelser'
    )
    verv = models.ForeignKey(
        Verv,
        on_delete=models.PROTECT,
        null=False,
        related_name='vervInnehavelser'
    )
    start = MyDateField(blank=False)
    slutt = MyDateField(blank=True, null=True)
    
    @property
    def aktiv(self):
        return self.start <= datetime.date.today() and (self.slutt == None or datetime.date.today() <= self.slutt)

    @property
    def kor(self):
        return self.verv.kor if self.verv_id else None
    
    @dbCache(paths=['medlem.__str__', 'verv.__str__'])
    def __str__(self):
        return f'{self.medlem.__str__()} -> {self.verv.__str__()}'
    
    class Meta:
        unique_together = ('medlem', 'verv', 'start')
        ordering = ['-start', '-slutt', '-pk']
        verbose_name_plural = 'vervinnehavelser'

    def clean(self, *args, **kwargs):
        validateStartSlutt(self)
        # Valider at dette medlemmet ikke har dette vervet i samme periode med en annen vervInnehavelse.
        if hasattr(self, 'verv') and hasattr(self, 'medlem'):
            if self.verv.stemmegruppeVerv:
                if VervInnehavelse.objects.filter(
                    ~Q(pk=self.pk),
                    stemmegruppeVerv(),
                    ~(Q(slutt__isnull=False) & Q(slutt__lt=self.start)),
                    ~qBool(self.slutt, trueOption=Q(start__gt=self.slutt)),
                    verv__kor=self.kor,
                    medlem=self.medlem,
                ).exists():
                    raise ValidationError(
                        _('Kan ikke ha flere stemmegruppeverv i samme kor samtidig'),
                        code='overlappingVervInnehavelse'
                    )
            else:
                if VervInnehavelse.objects.filter(
                    ~Q(pk=self.pk),
                    ~(Q(slutt__isnull=False) & Q(slutt__lt=self.start)),
                    ~qBool(self.slutt, trueOption=Q(start__gt=self.slutt)),
                    medlem=self.medlem,
                    verv=self.verv,
                ).exists():
                    raise ValidationError(
                        _('Kan ikke ha flere vervInnehavelser av samme verv samtidig'),
                        code='overlappingVervInnehavelse'
                    )

    def save(self, *args, **kwargs):
        self.clean()

        oldSelf = VervInnehavelse.objects.filter(pk=self.pk).first()

        super().save(*args, **kwargs)

        # Oppdater hvilke oppmøter man har basert på stemmegruppeVerv og permisjon

        # Per no ser e ikkje en ryddigar måte å gjør dette på, enn å bare prøv å minimer antall 
        # hendelser vi calle genererOppmøter på. Det e vanskelig å skaff hvilke oppmøter 
        # som blir lagt til og fjernet av en endring av varighet eller type av verv. Sammenlign
        # - "Medlemmer som har aktive stemmegruppeverv som ikke har permisjon den dagen."
        # - "Hendelsene som faller på dager der vi har endret et permisjon/stemmegruppeverv, 
        # eller dager vi ikke har endret dersom vi endrer typen verv."
        if self.verv.stemmegruppeVerv or self.verv.navn == 'Permisjon' or \
            (oldSelf and (oldSelf.verv.stemmegruppeVerv or oldSelf.verv.navn == 'Permisjon')):

            hendelser = Hendelse.objects.filter(kor=self.verv.kor)
            
            if not oldSelf:
                # Om ny vervInnehavelse, save på alle hendelser i varigheten
                hendelser.genererHendelseOppmøter(self.start, self.slutt)
            elif self.verv.stemmegruppeVerv != oldSelf.verv.stemmegruppeVerv or \
                (self.verv.navn == 'Permisjon') != (oldSelf.verv.navn == 'Permisjon'):
                # Om vi bytte hvilken type verv det er, save alle hendelser i hele perioden
                hendelser.genererHendelseOppmøter(self.start, self.slutt, oldSelf.start, oldSelf.slutt)
            else:
                # Om vi ikke bytte hvilken type verv det er, save hendelser som er 
                # mellom start og start, og mellom slutt og slutt
                if oldSelf.start != self.start:
                    hendelser.genererHendelseOppmøter(self.start, oldSelf.start)
                if oldSelf.slutt != self.slutt:
                    hendelser.genererHendelseOppmøter(self.slutt, oldSelf.slutt)
    
    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)

        # Om vi sletter vervInnehavelsen, save alle i varigheten
        if self.verv.stemmegruppeVerv or self.verv.navn == 'Permisjon':
            Hendelse.objects.filter(kor=self.verv.kor).genererHendelseOppmøter(self.start, self.slutt)


class Tilgang(DbCacheModel):
    navn = models.CharField(max_length=50)

    kor = models.ForeignKey(
        Kor,
        related_name='tilganger',
        on_delete=models.DO_NOTHING,
        null=True
    )

    verv = MyManyToManyField(
        Verv,
        related_name='tilganger',
        blank=True
    )

    beskrivelse = models.CharField(
        max_length=200, 
        default='',
        blank=True
    )

    bruktIKode = models.BooleanField(
        default=False,
        editable=False,
        help_text=toolTip('Hvorvidt tilgangen er brukt i kode og følgelig ikke kan endres på av brukere.'),
        verbose_name='Brukt i kode'
    )

    sjekkheftetSynlig = models.BooleanField(
        default=False,
        help_text=toolTip('Om de som har denne tilgangen skal vises som en gruppe i sjekkheftet.'),
        verbose_name='Synlig i sjekkheftet'
    )

    @dbCache(runOnNone=True)
    def get_absolute_url(self):
        return reverse('tilgang', args=[self.kor.navn, self.navn])

    @dbCache
    def __str__(self):
        if self.kor:
            return f'{self.kor.navn}-{self.navn}'
        return self.navn

    class Meta:
        unique_together = ('kor', 'navn')
        ordering = ['kor', 'navn']
        verbose_name_plural = 'tilganger'

    def clean(self, *args, **kwargs):
        validateBruktIKode(self)

    def delete(self, *args, **kwargs):
        validateM2MFieldEmpty(self, 'verv')
        super().delete(*args, **kwargs)


class Dekorasjon(DbCacheModel):
    navn = models.CharField(max_length=30)
    kor = models.ForeignKey(
        Kor,
        related_name='dekorasjoner',
        on_delete=models.DO_NOTHING,
        null=True
    )
    overvalør = models.OneToOneField(
        "self",
        related_name='undervalør',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    bruktIKode = models.BooleanField(
        default=False,
        editable=False,
        help_text=toolTip('Hvorvidt dekorasjonen er brukt i kode og følgelig ikke kan endres på av brukere.'),
        verbose_name='Brukt i kode'
    )

    def ikonUploadTo(instance, fileName):
        return os.path.join('dekorasjonsikoner/', f'{instance.pk}.{fileName.split(".")[-1]}')

    ikon = models.ImageField(upload_to=ikonUploadTo, null=True, blank=True)

    @dbCache(runOnNone=True)
    def get_absolute_url(self):
        return reverse('dekorasjon', args=[self.kor.navn, self.navn])

    @dbCache
    def __str__(self):
        return f'{self.navn}({self.kor.navn})'
    
    class Meta:
        unique_together = ('navn', 'kor')
        ordering = ['kor', 'navn']
        verbose_name_plural = 'dekorasjoner'

    def clean(self, *args, **kwargs):
        def validateUlikOvervalør(dekorasjon):
            if dekorasjon.overvalør.pk == dekorasjon.pk:
                raise ValidationError(
                    _(f'{dekorasjon} kan ikke ha seg selv som overvalør'),
                    code='overvalørUgyldig',
                )

        def validateOvervalørStart(dekorasjon):
            ugyldigInnehavelse = dekorasjon.dekorasjonInnehavelser \
                .filter(medlem__dekorasjonInnehavelser__dekorasjon=dekorasjon.overvalør) \
                .annotate(overvalørStart=F('medlem__dekorasjonInnehavelser__start')) \
                .filter(overvalørStart__lt=F('start')).first()
            if ugyldigInnehavelse is not None:
                raise ValidationError(
                    _(f'{ugyldigInnehavelse.medlem} kan ikke ha fått dekorasjonen {ugyldigInnehavelse.dekorasjon} ({ugyldigInnehavelse.start}) etter {ugyldigInnehavelse.dekorasjon.overvalør} ({ugyldigInnehavelse.overvalørStart})'),
                    code='dekorasjonInnehavelseUgyldigDato'
                )

        def validateUndervalørInnehas(dekorasjon):
            ugyldigMedlem = Medlem.objects \
                .filter(dekorasjonInnehavelser__dekorasjon=dekorasjon) \
                .exclude(dekorasjonInnehavelser__dekorasjon=dekorasjon.undervalør) \
                .first()
            if ugyldigMedlem is not None:
                raise ValidationError(
                    _(f'{ugyldigMedlem} mangler undervaløren {dekorasjon.undervalør}, som kreves for å få {dekorasjon}'),
                    code='undervalørMangler'
                )

        if hasattr(self, 'undervalør'):
            validateUlikOvervalør(self.undervalør)
            validateUndervalørInnehas(self)
            validateOvervalørStart(self.undervalør)
        if self.overvalør is not None:
            validateUlikOvervalør(self)
            validateUndervalørInnehas(self.overvalør)
            validateOvervalørStart(self)

        if self.pk and self.ikon and self.ikon != Dekorasjon.objects.get(pk=self.pk).ikon:
            if max(self.ikon.width, self.ikon.height) > 40:
                raise ValidationError('Ikonet kan ikkje vær større enn 40*40 piksler')

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)


class DekorasjonInnehavelse(DbCacheModel):
    medlem = models.ForeignKey(
        Medlem,
        on_delete=models.PROTECT,
        null=False,
        related_name='dekorasjonInnehavelser'
    )
    dekorasjon = models.ForeignKey(
        Dekorasjon,
        on_delete=models.PROTECT,
        null=False,
        related_name='dekorasjonInnehavelser'
    )
    start = MyDateField(null=False)

    vrangstrupeSpørsmål = models.CharField(max_length=255, blank=True, verbose_name='Spørsmål')
    vrangstrupeSvar = models.CharField(max_length=255, blank=True, verbose_name='Svar')
    vrangstrupeDeviice = models.TextField(blank=True, verbose_name='Deviice')

    @property
    def kor(self):
        return self.dekorasjon.kor if self.dekorasjon_id else None

    @dbCache(paths=['medlem.__str__', 'dekorasjon.__str__'])
    def __str__(self):
        return f'{self.medlem.__str__()} -> {self.dekorasjon.__str__()}'

    class Meta:
        unique_together = ('medlem', 'dekorasjon', 'start')
        ordering = ['-start', '-pk']
        verbose_name_plural = 'dekorasjoninnehavelser'

    def clean(self, *args, **kwargs):
        '''
        Sjekke at medlemmet ikkje allerede har den dekorasjoen.
        Sjekke også om medlemmet innehar eventuell undervalør, og at startdato er kompatibel.
        '''
        if DekorasjonInnehavelse.objects.filter(
            ~Q(pk=self.pk),
            medlem=self.medlem,
            dekorasjon=self.dekorasjon
        ).exists():
            raise ValidationError(
                _('Kan ikke ha flere dekorasjonInnehavelser av samme dekorasjon samtidig'),
                code='duplicateDekorasjonInnehavelse'
            )

        kanHaUndervalør = hasattr(self.dekorasjon, 'undervalør')
        if kanHaUndervalør:
            undervalør = self.dekorasjon.undervalør.dekorasjonInnehavelser.filter(medlem__id=self.medlem.pk).first()
            if undervalør is None:
                raise ValidationError(
                    _(f'Dekorasjonen {self.dekorasjon} krever {self.dekorasjon.undervalør}'),
                    code='undervalørMangler'
                )
            elif self.start < undervalør.start:
                raise ValidationError(
                    _(f'Dekorasjonsinnehavelsen {self} kan ikke ha startdato før {undervalør.dekorasjon} ({undervalør.start})'),
                    code='dekorasjonInnehavelseUgyldigDato'
                )
        kanHaOvervalør = self.dekorasjon.overvalør is not None
        if kanHaOvervalør:
            overvalør = self.dekorasjon.overvalør.dekorasjonInnehavelser.filter(medlem__id=self.medlem.pk).first()
            if overvalør is not None and self.start > overvalør.start:
                raise ValidationError(
                    _(f'Dekorasjonsinnehavelsen {self} kan ikke ha startdato etter {overvalør.dekorasjon} ({overvalør.start})'),
                    code='dekorasjonInnehavelseUgyldigDato'
                )

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    def canDelete(self):
        return not (self.vrangstrupeDeviice or self.vrangstrupeSpørsmål or self.vrangstrupeSvar)

    def delete(self, *args, **kwargs):
        if not self.canDelete():
            raise IntegrityError('Kan ikke slette dekorasjonsInnehavelse som har data på seg')
        super().delete(*args, **kwargs)


class Turne(DbCacheModel):
    navn = models.CharField(max_length=30)
    kor = models.ForeignKey(
        Kor,
        related_name='turneer',
        on_delete=models.DO_NOTHING,
        null=True
    )

    start = MyDateField(null=False)
    slutt = MyDateField(null=True, blank=True)

    beskrivelse = models.TextField(blank=True)

    medlemmer = MyManyToManyField(
        Medlem,
        related_name='turneer',
        blank=True
    )

    @dbCache(runOnNone=True)
    def get_absolute_url(self):
        return reverse('turne', args=[self.kor.navn, self.start.year, self.navn])

    @dbCache
    def __str__(self):
        if self.kor:
            return f'{self.navn}({self.kor.navn}, {self.start.year})'
        return self.navn

    class Meta:
        unique_together = ('kor', 'navn', 'start')
        ordering = ['kor', '-start', 'navn']
        verbose_name_plural = 'turneer'
    
    def clean(self, *args, **kwargs):
        validateStartSlutt(self)

    def save(self, *args, **kwargs):
        self.clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        validateM2MFieldEmpty(self, 'medlemmer')
        super().delete(*args, **kwargs)


class HendelseQuerySet(models.QuerySet):
    def genererHendelseOppmøter(self, *dates):
        'Call genererOppmøter på hendelser mellom minste og støste Date i dates. None skal tolkes som date.max'
        for hendelse in self.filter(
            qBool(True) if None in dates else Q(startDate__lte=max(dates)), 
            startDate__gte=min([d for d in dates if d != None]), 
        ):
            hendelse.genererOppmøter()

    def annotateDirigentTilstede(self):
        return self.annotate(
            dirigentTilstede=Exists(Oppmøte.objects.filter(
                vervInnehavelseAktiv('medlem__vervInnehavelser'),
                medlem__vervInnehavelser__verv__navn='Dirigent',
                fravær__isnull=False,
                medlem__vervInnehavelser__verv__kor=OuterRef('kor'),
                hendelse=OuterRef('pk')
            ))
        )


class Hendelse(DbCacheModel):
    objects = HendelseQuerySet.as_manager()

    navn = models.CharField(max_length=60)

    @property
    def prefiksArray(self):
        return self.navn[1:].split(']')[0].split() if self.navn.startswith('[') else []
    
    @property
    def undergruppeAntall(self):
        if self.kategori != Hendelse.UNDERGRUPPE:
            return None
        antall = next(iter([p for p in self.prefiksArray if p.startswith('#')]), None)
        if antall and antall[1:] and antall[1:].isnumeric():
            return int(antall[1:])
    
    @property
    def navnMedPrefiks(self):
        if self.navn.startswith('['):
            return self.navn[2:].strip() if self.navn.startswith('[]') else self.navn
        
        if self.kor.navn == consts.Kor.Sangern:
            return f'[Sangern] {self.navn}'
        
        if self.kategori == Hendelse.FRIVILLIG:
            return self.navn
        
        return f'[{self.get_kategori_display().upper()}] {self.navn}'

    beskrivelse = models.TextField(blank=True)
    sted = models.CharField(blank=True, max_length=50)

    kor = models.ForeignKey(
        'Kor',
        related_name='hendelser',
        on_delete=models.SET_NULL,
        null=True
    )

    # Oblig e aktiv avmelding, med fraværsføring
    # Påmelding e aktiv påmelding
    # Frivilling e uten føring av oppmøte/fravær
    # Undergruppe er for undergrupper, kommer bare i de koristene sin kalender, klassisk barvakter
    OBLIG, PÅMELDING, FRIVILLIG, UNDERGRUPPE = 'O', 'P', 'F', 'U'
    KATEGORI_CHOICES = ((OBLIG, 'Oblig'), (PÅMELDING, 'Påmelding'), (FRIVILLIG, 'Frivillig'), (UNDERGRUPPE, 'Undergruppe'))
    kategori = models.CharField(max_length=1, choices=KATEGORI_CHOICES, null=False, blank=False, default=OBLIG, help_text=toolTip('Ikke endre dette uten grunn!'))

    startDate = MyDateField(blank=False, verbose_name='Start dato', help_text=toolTip(\
        'Oppmøtene for hendelsen, altså for fraværsføring og fraværsmelding, ' + 
        'genereres av hvilke medlemmer som er aktive i koret på denne datoen, ' + 
        'og ikke har permisjon'))
    startTime = MyTimeField(blank=True, null=True, verbose_name='Start tid')

    sluttDate = MyDateField(blank=True, null=True, verbose_name='Slutt dato')
    sluttTime = MyTimeField(blank=True, null=True, verbose_name='Slutt tid')

    @property
    def start(self):
        'Start av hendelsen som datetime eller date'
        if self.startTime:
            return datetime.datetime.combine(self.startDate, self.startTime)
        return self.startDate

    @property
    def slutt(self):
        'Slutt av hendelsen som datetime, date eller None'
        if not self.sluttTime:
            return self.sluttDate
        
        if self.sluttDate:
            return datetime.datetime.combine(self.sluttDate, self.sluttTime)
        
        return datetime.datetime.combine(self.startDate, self.sluttTime)

    @property
    def varighet(self):
        return int((self.slutt - self.start).total_seconds() // 60) if self.sluttTime else None
    
    @property
    def kalenderMedlemmer(self):
        'Omvendte av Medlem.getHendelser, returne queryset av medlemmer som skal få opp dette i kalendern sin.'
        return Medlem.objects.filter(# Dem som e aktiv no
            vervInnehavelseAktiv(),
            stemmegruppeVerv('vervInnehavelser__verv', includeDirr=True),
            vervInnehavelser__verv__kor__navn__in=consts.bareStorkorNavn if self.kor.navn == consts.Kor.Sangern else [self.kor.navn]
        ).filter(# Og som begynt før hendelsen her (og undergruppe da)
            Q(oppmøter__hendelse=self) if self.kategori == Hendelse.UNDERGRUPPE else qBool(True),
            stemmegruppeVerv('vervInnehavelser__verv', includeDirr=True),
            vervInnehavelser__start__lte=self.startDate,
            vervInnehavelser__verv__kor__navn__in=consts.bareStorkorNavn if self.kor.navn == consts.Kor.Sangern else [self.kor.navn]
        )

    @property
    def oppmøteMedlemmer(self):
        'Dette gir deg basert på stemmegruppeverv og permisjon, hvilke medlemmer som burde ha oppmøter for hendelsen'
        if self.kategori in [Hendelse.FRIVILLIG, Hendelse.UNDERGRUPPE]:
            return Medlem.objects.none()
        
        return Medlem.objects.filter(# Skaff aktive korister...
            vervInnehavelseAktiv(dato=self.startDate),
            stemmegruppeVerv('vervInnehavelser__verv', includeDirr=True),
            korLookup(self.kor, 'vervInnehavelser__verv__kor'),
        ).annotatePermisjon(kor=self.kor, dato=self.startDate).filter(# ...som ikke har permisjon
            permisjon=False
        ).distinct() # distinct fordi dirigenten også kan syng i koret

    def addOppmøter(self, medlemmer):
        'Legg til oppmøtan til disse medlemman'
        for medlem in medlemmer.filter(~Q(oppmøter__hendelse=self)):
            self.oppmøter.create(medlem=medlem, hendelse=self, ankomst=self.defaultAnkomst)

    def removeOppmøter(self, medlemmer, oldSelf=None, softDelete=True):
        'Fjerne oppmøter til medlemman som ikkje e i medlemmer lista.'
        self.oppmøter.filter(
            ~Q(medlem__in=medlemmer),
            qBool(True) if not softDelete else Q(
                fravær__isnull=True,
                ankomst=oldSelf.defaultAnkomst,
                melding=''
            )
        ).delete()

    def fiksOppmøteAnkomst(self, oldSelf):
        'Sett oppmøtan sin ankomst til den nye default ankomsten, dersom de ikke har en melding.'
        if self.defaultAnkomst != oldSelf.defaultAnkomst:
            for oppmøte in self.oppmøter.filter(melding=''):
                oppmøte.ankomst = self.defaultAnkomst
                oppmøte.save()

    def genererOppmøter(self, undergruppeMedlemmer=None, oldSelf=None, softDelete=True):
        '''
        Legg til og fjerner så hendelsen har oppmøtene den skal ha. 
        Sletter ikke oppmøter som har informasjon assosiert med seg, om ikke softDelete er False. 
        Calles fra addHendelseMedlemmer formet med undergruppeMedlemmer, når det e en undergruppe hendelse. 
        '''
        if self.startDate < getHalvårStart():
            # Ikkje legg til eller slett oppmøter fra tidligere semestre
            return

        if not oldSelf:
            oldSelf = Hendelse.objects.filter(pk=self.pk).first()

        if self.kategori != Hendelse.UNDERGRUPPE:
            self.addOppmøter(self.oppmøteMedlemmer)
            self.removeOppmøter(self.oppmøteMedlemmer, oldSelf=oldSelf, softDelete=softDelete)
        else:
            medlemmer = Medlem.objects.none()
            if self.prefiksArray:
                medlemmer |= Medlem.objects.filter(
                    vervInnehavelseAktiv(dato=self.startDate),
                    vervInnehavelser__verv__tilganger__navn__in=self.prefiksArray,
                    vervInnehavelser__verv__tilganger__kor=self.kor
                ).distinct()

            if undergruppeMedlemmer:
                medlemmer |= undergruppeMedlemmer

            self.addOppmøter(medlemmer)
            if undergruppeMedlemmer:
                self.removeOppmøter(medlemmer, oldSelf=oldSelf, softDelete=softDelete)

        if oldSelf:
            self.fiksOppmøteAnkomst(oldSelf)

    def getStemmeFordeling(self):
        '''
        Returne dict med stemmefordelingen på en hendelse, der key er stemmegruppen (len=2), 
        og valuen med en liste av antall som KOMMER, KOMMER_KANSKJE og KOMMER_IKKE i den stemmegruppen. 
        '''
        stemmefordeling = {key: [0, 0, 0] for key in self.kor.stemmegrupper()}

        for oppmøte in MedlemQuerySet.annotateStemmegruppe(self.oppmøter, kor=self.kor, pkPath='medlem__pk'):
            if not oppmøte.stemmegruppe:
                # Skip dirigenten
                continue
            stemmefordeling[oppmøte.stemmegruppe][[Oppmøte.KOMMER, Oppmøte.KOMMER_KANSKJE, Oppmøte.KOMMER_IKKE].index(oppmøte.ankomst)] += 1
            
        return stemmefordeling
    
    @property
    def defaultAnkomst(self):
        if self.kategori in [Hendelse.OBLIG, Hendelse.UNDERGRUPPE]:
            return Oppmøte.KOMMER
        return Oppmøte.KOMMER_KANSKJE

    def get_absolute_url(self):
        return reverse('hendelse', args=[self.pk])

    @dbCache
    def __str__(self):
        return f'{self.navn[2:].strip() if self.navn.startswith("[]") else self.navn}({self.startDate})'

    class Meta:
        unique_together = ('kor', 'navn', 'startDate')
        ordering = ['startDate', 'startTime', 'navn', 'kor']
        verbose_name_plural = 'hendelser'

    def clean(self, *args, **kwargs):
        # Sjekk at navn har opptil et sett matchende '[' og ']' på begynnelsen
        if '[' in self.navn or ']' in self.navn:
            if not self.navn.startswith('[') or self.navn.count('[') != 1 or self.navn.count(']') != 1:
                raise ValidationError(
                    _('Firkantede parenteser i hendelse navn må være på starten, må matche hverandre, og maks et sett.'),
                    code='invalidPrefix'
                )
        
        # Validering av start og slutt dato
        if (self.startDate == self.sluttDate):
            raise ValidationError(
                _('startDate og sluttDate må være ulik, eller verken'), 
                code='startAndEndDate'
            )
        
        # Validering av start og slutt time
        if bool(self.startTime) != bool(self.sluttTime): # Dette er XOR
            raise ValidationError(
                _('Må ha både startTime og sluttTime eller verken'),
                code='startAndEndTime'
            )
        
        if self.slutt:
            validateStartSlutt(self, canEqual=False)
            
        if self.kor.navn == consts.Kor.Sangern and self.kategori in [Hendelse.OBLIG, Hendelse.PÅMELDING]:
            raise ValidationError(
                _('Sangern kan ikke ha obligatoriske hendelser'),
                code='sangernOblig'
            )

        # Sjekk at varigheten på en obligatorisk hendelse ikke e meir enn 12 timer
        if self.kategori == Hendelse.OBLIG and 720 < (self.varighet or 0):
            raise ValidationError(
                _('En obligatorisk hendelse kan ikke vare lengere enn 12 timer'),
                code='tooLongDuration'
            )

        # Herunder kjem validering av relaterte oppmøter, om den ikkje e lagret ennå, skip dette
        if not self.pk:
            return
        
        if self.oppmøter.filter(fravær__isnull=False).exists() and self.varighet == None:
            raise ValidationError(
                _(f'Kan ikke ha fravær på en hendelse uten varighet'),
                code='fraværUtenVarighet'
            )

        # Sjekk at hendelsen vare lenger enn det største fraværet
        if (self.varighet or 0) < (self.oppmøter.filter(fravær__isnull=False).aggregate(Max('fravær')).get('fravær__max') or 0):
            raise ValidationError(
                _(f'Å lagre dette vil føre til at noen får mere fravær enn varigheten av hendelsen.'),
                code='merFraværEnnHendelse'
            )
    
    def save(self, *args, **kwargs):
        self.clean()

        oldSelf = Hendelse.objects.filter(pk=self.pk).first()

        oldMedlemmer = [] if not oldSelf else list(oldSelf.kalenderMedlemmer)

        super().save(*args, **kwargs)

        self.genererOppmøter(oldSelf=oldSelf)

        newMedlemmer = list(self.kalenderMedlemmer)

        changed = not oldSelf or any([getattr(self, f) != getattr(oldSelf, f) for f in self.__dict__.keys() if not f.startswith('_')])

        if os.environ.get('GOOGLE_CALENDAR_TOKEN_PATH') and (changed or oldMedlemmer != newMedlemmer):
            # Bare oppdater Google Calendar om noko har endra seg, for å unngå API spam
            updateGoogleCalendar(self, changed=changed, oldMedlemmer=oldMedlemmer, newMedlemmer=newMedlemmer)

    def delete(self, *args, **kwargs):
        if os.environ.get('GOOGLE_CALENDAR_TOKEN_PATH'):
            # Hendelsen sin pk blir None når den slettes, så vi må pass den videre separat her
            updateGoogleCalendar(self, oldMedlemmer=list(self.kalenderMedlemmer), hendelsePK=self.pk)

        super().delete(*args, **kwargs)


class Oppmøte(DbCacheModel):
    medlem = models.ForeignKey(
        Medlem,
        on_delete=models.CASCADE,
        null=False,
        related_name='oppmøter'
    )

    hendelse = models.ForeignKey(
        Hendelse,
        on_delete=models.CASCADE,
        null=False,
        related_name='oppmøter'
    )

    fravær = models.PositiveSmallIntegerField(null=True, blank=True)
    'Om fravær er None tolkes det som ikke møtt'

    GYLDIG, IKKE_BEHANDLET, UGYLDIG = True, None, False
    GYLDIG_CHOICES = ((GYLDIG, 'Gyldig'), (IKKE_BEHANDLET, 'Ikke behandlet'), (UGYLDIG, 'Ugyldig'))
    gyldig = models.BooleanField(null=True, blank=True, choices=GYLDIG_CHOICES, default=IKKE_BEHANDLET)
    'Om minuttene du hadde av fravær var gyldige'

    @property
    def minutterBorte(self):
        if self.fravær == None:
            return self.hendelse.varighet
        return self.fravær

    KOMMER, KOMMER_KANSKJE, KOMMER_IKKE = True, None, False
    ANKOMST_CHOICES = ((KOMMER, 'Kommer'), (KOMMER_KANSKJE, 'Kommer kanskje'), (KOMMER_IKKE, 'Kommer ikke'))
    ankomst = models.BooleanField(null=True, blank=True, choices=ANKOMST_CHOICES, default=KOMMER_KANSKJE)

    melding = models.TextField(blank=True)

    @property
    def fraværTekst(self):
        '''
        Brukes som lenke tekst i semesterplan, og skrives før lenker i ical eksporten. 
        Om ingenting returnes skal fraværet ikke lenkes til. 
        '''
        if self.hendelse.startDate < datetime.date.today():
            if self.hendelse.kategori == Hendelse.OBLIG and self.hendelse.varighet:
                return f'{self.minutterBorte} min {"" if self.gyldig else "u"}gyldig fravær'
        elif self.hendelse.kategori in [Hendelse.OBLIG, Hendelse.PÅMELDING]:
            if self.ankomst != self.hendelse.defaultAnkomst or self.melding != '':
                return 'Se melding'
            else:
                return 'Søk fravær' if self.hendelse.kategori == Hendelse.OBLIG else 'Meld ankomst'

    @property
    def kor(self):
        return self.hendelse.kor if self.pk else None
    
    @dbCache(runOnNone=True)
    def get_absolute_url(self):
        return reverse('meldFravær', args=[self.medlem.pk, self.hendelse.pk])

    @dbCache(paths=['hendelse.__str__', 'medlem.__str__'])
    def __str__(self):
        if self.hendelse.kategori == Hendelse.OBLIG:
            return f'Fraværssøknad {self.medlem} -> {self.hendelse}'
        elif self.hendelse.kategori == Hendelse.PÅMELDING:
            return f'Påmelding {self.medlem} -> {self.hendelse}'
        else:
            return f'Oppmøte {self.medlem} -> {self.hendelse}'

    class Meta:
        unique_together = ('medlem', 'hendelse')
        ordering = ['-hendelse', 'medlem']
        verbose_name_plural = 'oppmøter'

    def clean(self, *args, **kwargs):
        # Valider mengden fravær
        if self.fravær != None and self.hendelse.varighet == None:
            raise ValidationError(
                _(f'Kan ikke ha fravær på en hendelse uten varighet'),
                code='fraværUtenVarighet'
            )
        
        if self.fravær and self.fravær > (self.hendelse.varighet or 0):
            raise ValidationError(
                _('Kan ikke ha mere fravær enn varigheten av hendelsen.'),
                code='merFraværEnnHendelse'
            )

    def save(self, *args, **kwargs):
        self.clean()

        oldSelf = Oppmøte.objects.filter(pk=self.pk).first()

        if oldSelf:
            # Dersom melding har endret seg, og gyldig er UGYLDIG, endre gyldig til IKKE_BEHANDLET.
            if self.gyldig == Oppmøte.UGYLDIG and oldSelf.melding != self.melding:
                self.gyldig = Oppmøte.IKKE_BEHANDLET

            # Dersom de har en epost, og en gyldig endres til GYLDIG eller UGYLDIG, skyt de en epost
            if self.medlem.epost and self.medlem.innstillinger.get('epost', 0) & 2**0 == 0 \
                and self.hendelse.kategori == Hendelse.OBLIG and self.gyldig != Oppmøte.IKKE_BEHANDLET and self.gyldig != oldSelf.gyldig:
                mail.send_mail(
                    subject=f'Fraværssøknad besvart for {self.hendelse}',
                    message=f'Markert som: {"Gyldig" if self.gyldig else "Ugyldig"} fravær\nLenke: {"http://" + mytxsSettings.ALLOWED_HOSTS[0] + self.get_absolute_url()}\nMelding:\n{self.melding}',
                    from_email=None,
                    recipient_list=[self.medlem.epost]
                )
        
        super().save(*args, **kwargs)


class Lenke(DbCacheModel):
    navn = models.CharField(max_length=255)
    lenke = models.CharField(max_length=255)
    synlig = models.BooleanField(default=False, help_text=toolTip('Om denne lenken skal være synlig på MyTXS'))
    redirect = models.BooleanField(default=False, help_text=toolTip('Om denne lenken skal kunne redirectes til'))

    @property
    def redirectUrl(self):
        if self.pk and self.redirect:
            return 'http://' + mytxsSettings.ALLOWED_HOSTS[0] + reverse('lenkeRedirect', args=[self.kor.navn, self.navn])

    kor = models.ForeignKey(
        'Kor',
        related_name='lenker',
        on_delete=models.SET_NULL,
        null=True
    )

    @dbCache
    def __str__(self):
        return f'{self.navn}({self.kor})'
    
    class Meta:
        unique_together = ('kor', 'navn')
        ordering = ['kor', 'navn', '-pk']
        verbose_name_plural = 'lenker'


class Repertoar(DbCacheModel):
    navn = models.CharField(max_length=100)

    kor = models.ForeignKey(
        'Kor',
        related_name='repertoar',
        on_delete=models.SET_NULL,
        null=True
    )

    dato = MyDateField(blank=True, null=True)

    synlig = models.BooleanField(
        default=False,
        help_text=toolTip('Om dette repertoaret alltid skal være synlig øverst i notearkivet.')
    )

    def get_absolute_url(self):
        return reverse('repertoar', args=[self.kor.navn, self.navn])

    @dbCache
    def __str__(self):
        if self.dato and self.dato.day == 1 and self.dato.month in [1, 8]:
            return self.navn
        return f'{self.navn}({self.dato})' if self.dato else self.navn

    class Meta:
        unique_together = ('kor', 'navn',)
        ordering = ['kor', '-dato', 'navn', '-pk']
        verbose_name_plural = 'repertoar'


class SangQuerySet(models.QuerySet):
    def filtrerLeseTilgang(self, medlem):
        'Hvilke sanger et medlem har lesetilgang til er ganske sammensatt, så vi tar det her for å unngå å måtta implementer det fleir gong.'
        return self.filter(
            Exists(Sang.objects.filter( # Storkor
                Q(kor__navn=consts.Kor.TXS), # Må mappe fra TXS til TSS og TKS
                Exists(Kor.objects.filter( # Har tilgang om du noen sinne har sunget i storkor
                    Q(
                        stemmegruppeVerv(includeDirr=True), 
                        verv__vervInnehavelser__medlem=medlem
                    ) | Q(
                        dekorasjoner__navn=consts.innbudtMedlemDekorasjonNavn,
                        dekorasjoner__dekorasjonInnehavelser__medlem=medlem
                    ),
                    navn__in=consts.bareStorkorNavn
                )),
                pk=OuterRef('pk')
            )) |
            Exists(Sang.objects.filter( # Småkor
                stemmegruppeVerv('kor__verv', includeDirr=True),
                vervInnehavelseAktiv('kor__verv__vervInnehavelser') | # Aktive har tilgang til alt
                Q( # Gammel småkorist, isafall:
                    Q(repertoar__dato__lt=(datetime.datetime.now() - datetime.timedelta(hours=12)).date()) | # Sangen e på et repertoar fra et tidligar semester
                    Q(repertoar__dato__isnull=True) # Sangen har ingen repertoar eller e på et repertoar uten dato
                ),
                kor__verv__vervInnehavelser__medlem=medlem,
                kor__navn__in=consts.bareSmåkorNavn,
                pk=OuterRef('pk')
            ))
        )


class Sang(DbCacheModel):
    objects = SangQuerySet.as_manager()

    navn = models.CharField(max_length=100)

    kor = models.ForeignKey(
        'Kor',
        related_name='sanger',
        on_delete=models.SET_NULL,
        null=True
    )

    kortype = models.CharField(
        choices=BLANK_CHOICE_DASH + [(s, s) for s in ['Mannskor', 'Damekor', 'Blandakor', 'Begge']],
        blank=True
    )

    repertoar = MyManyToManyField(
        Repertoar,
        related_name='sanger',
        blank=True
    )

    notis = models.TextField(blank=True)

    def get_absolute_url(self):
        return reverse('sang', args=[self.kor.navn, self.navn])

    @dbCache
    def __str__(self):
        return f'{self.navn}'

    class Meta:
        constraints = [models.UniqueConstraint('kor', Lower('navn'), name='sang_unique_name')]
        ordering = ['kor', 'navn', '-pk']
        verbose_name_plural = 'sanger'

    def clean(self, *args, **kwargs):
        # Fordi vi ikkje kan få inn unaccent som en db level constraint, fikse vi det heller her. 
        if Sang.objects.filter(~Q(pk=self.pk), kor=self.kor, navn__unaccent__iexact=self.navn).exists():
            raise ValidationError('Finnes allerede en sang som heter dette.')

    def save(self, *args, **kwargs):
        self.clean(self)
        super().save(*args, **kwargs)


class SangQuerySet(models.QuerySet):
    def annotateRelevant(self, medlemStemmegruppe):
        if not medlemStemmegruppe:
            return self.annotate(relevant=Q(fil__endswith='.pdf'))
        return self.alias(
            medlemStemmegruppe=V(medlemStemmegruppe)
        ).annotate(relevant=Q(fil__endswith='.pdf') | Q(
            ~Q(stemmegruppe='') & Q(
                Q(stemmegruppe__contains=medlemStemmegruppe) |
                Q(medlemStemmegruppe__contains=F('stemmegruppe'))
            )
        ))


class SangFil(DbCacheModel):
    objects = SangQuerySet.as_manager()

    navn = models.CharField(max_length=100, blank=True)

    sang = models.ForeignKey(
        Sang,
        on_delete=models.CASCADE,
        null=False,
        related_name='filer'
    )

    stemmegruppe = models.CharField(
        max_length=3,
        choices=[(s, s) for s in getStemmegrupper('SATB', 1, 2)],
        blank=True
    )

    skjul = models.BooleanField(default=False)

    def filUploadTo(instance, fileName):
        return os.path.join('notearkiv/', str(instance.pk) + instance.filtypeMedPunktum)

    # Det ligger noen filer i notearkivet som ikkje matche dette heller: Filer uten type, zip filer og mer gøy. 
    NOTEARKIV_TILLATTE_FILTYPER = ['avi', 'dorico', 'm4a', 'm4v', 'mid', 'midi', 'mp3', 'mp4', 'mscz', 'musicxml', 'musx', 'mxl', 'pdf', 'sib', 'wav', 'wma', 'wmv']
    fil = models.FileField(
        upload_to=filUploadTo, 
        null=False, 
        blank=False,
        validators=[FileExtensionValidator(allowed_extensions=NOTEARKIV_TILLATTE_FILTYPER)]
    )

    @property
    def filtype(self):
        return '' if '.' not in self.fil.name else self.fil.name.split('.')[-1].lower()

    @property
    def filtypeMedPunktum(self):
        return ('.' + filtype) if (filtype := self.filtype) else ''

    @property
    def kor(self):
        return self.sang.kor if self.sang_id else None

    @dbCache
    def __str__(self):
        if self.navn:
            return self.navn + self.filtypeMedPunktum
        if self.stemmegruppe:
            return self.stemmegruppe + self.filtypeMedPunktum
        return self.sang.navn + self.filtypeMedPunktum

    class Meta:
        constraints = [models.UniqueConstraint(
            F('sang'), F('navn'), F('stemmegruppe'),
            Lower(Substr(F('fil'), StrIndex(F('fil'), V('.')) + 1)),
            name='sangFil_unique_on_extention'
        )]
        ordering = ['sang', stemmegruppeOrdering(fieldName='stemmegruppe'), 'navn', '-pk']
        verbose_name_plural = 'sangfiler'

    def clean(self, *args, **kwargs):
        # Rensk nye pdfer for javascript og lignende
        if isinstance(self.fil.file, ContentFile) and self.filtype == 'pdf':
            bytesBefore = self.fil.file.read()
            if scan_bytes(bytesBefore).risk_level == "none":
                return
            self.fil.file = ContentFile(sanitize_bytes(bytesBefore), name=self.fil.name)

    def save(self, *args, **kwargs):
        self.clean()

        if not self.stemmegruppe and self._state.adding:
            if '.' in self.navn:
                self.navn = '.'.join(self.navn.split('.')[:-1])

            self.stemmegruppe = gjettStemmegruppe(self.navn)

        super().save(*args, **kwargs)
