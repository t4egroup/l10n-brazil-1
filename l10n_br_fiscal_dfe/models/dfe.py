# Copyright (C) 2023 KMEE Informatica LTDA
# License AGPL-3 or later (http://www.gnu.org/licenses/agpl)

import logging
import re
import time

from erpbrasil.transmissao import TransmissaoSOAP
from nfelib.nfe.ws.edoc_legacy import NFeAdapter as edoc_nfe
from requests import Session

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..tools import utils

_logger = logging.getLogger(__name__)


class DFe(models.Model):
    _name = "l10n_br_fiscal.dfe"
    _inherit = ["mail.thread", "mail.activity.mixin"]
    _description = "Consult DF-e"
    _order = "id desc"
    _rec_name = "display_name"

    # Teto de chamadas por execução e pausa entre elas: a SEFAZ bloqueia
    # o CNPJ por uma hora ("656 - Consumo Indevido") quando a
    # DistribuiçãoDFe é chamada em rajada. 20 chamadas cobrem até 1000
    # documentos (50 por resposta), o bastante para uma carga normal sem
    # parecer rajada.
    MAX_REQUESTS_PER_RUN = 20
    SECONDS_BETWEEN_REQUESTS = 2

    display_name = fields.Char(compute="_compute_display_name")

    gestum_blocked_until = fields.Datetime(
        string="Bloqueado pela SEFAZ até",
        readonly=True,
        help="Preenchido quando a SEFAZ responde 656 (consumo indevido). "
             "Enquanto estiver no futuro, novas consultas são recusadas "
             "localmente, para não estender o bloqueio.",
    )

    gestum_next_query_after = fields.Datetime(
        string="Próxima consulta liberada a partir de",
        readonly=True,
        help="A SEFAZ exige esperar cerca de uma hora antes de repetir a "
             "consulta quando a anterior não trouxe documento novo. "
             "Consultar antes disso é o que provoca o bloqueio por consumo "
             "indevido.",
    )

    gestum_force_next_query = fields.Boolean(
        string="Consultar mesmo assim (assumo o risco)",
        help="Libera UMA consulta dentro do intervalo de proteção. Use só "
             "se tiver certeza de que há documento novo esperando: se não "
             "houver, a SEFAZ bloqueia este CNPJ por uma hora, e o bloqueio "
             "atinge qualquer software que a empresa use. A marcação é "
             "consumida na próxima consulta.",
    )

    company_id = fields.Many2one(comodel_name="res.company", string="Company")

    version = fields.Selection(related="company_id.dfe_version")

    environment = fields.Selection(related="company_id.dfe_environment")

    last_nsu = fields.Char(string="Last NSU", size=25, default="0")

    last_query = fields.Datetime(string="Last query")

    imported_document_ids = fields.One2many(
        comodel_name="l10n_br_fiscal.document",
        inverse_name="dfe_id",
        string="Imported Documents",
    )

    use_cron = fields.Boolean(
        default=False,
        string="Download new documents automatically",
        help="If activated, allows new manifestations to be automatically "
        "searched with a Cron",
    )

    @api.depends("company_id.name", "last_nsu")
    def _compute_display_name(self):
        for dfe in self:
            dfe.display_name = f"{dfe.company_id.name} - NSU: {dfe.last_nsu}"

    @api.model
    def _get_processor(self):
        certificado = self.env.company._get_br_ecertificate()
        session = Session()
        session.verify = False
        return edoc_nfe(
            TransmissaoSOAP(certificado, session),
            self.company_id.state_id.ibge_code,
            versao=self.version,
            ambiente=self.environment,
        )

    @api.model
    def validate_distribution_response(self, result):
        valid = False
        message = result.resposta.xMotivo
        if result.retorno.status_code != 200:
            code = result.retorno.status_code
        elif result.resposta.cStat != "138":
            code = result.resposta.cStat
        else:
            valid = True

        if not valid:
            # 656 = "Rejeicao: Consumo Indevido": a SEFAZ passa a recusar
            # este CNPJ por uma hora. Insistir durante o bloqueio é o que
            # transforma uma hora em punição maior, então o bloqueio é
            # registrado e respeitado localmente (ver
            # _document_distribution). A hora é contada do momento da
            # resposta, que é quando o relógio da SEFAZ começa.
            if str(code) == "656":
                self.gestum_blocked_until = fields.Datetime.add(
                    fields.Datetime.now(), hours=1
                )
                self.message_post(body=_(
                    "A SEFAZ recusou a consulta por CONSUMO INDEVIDO (656) e "
                    "bloqueou este CNPJ até %(until)s. O bloqueio é do CNPJ no "
                    "serviço da SEFAZ, não deste sistema: qualquer outro "
                    "software da empresa também fica sem consultar nesse "
                    "período. Novas tentativas daqui só serão feitas após esse "
                    "horário.",
                    until=self.gestum_blocked_until,
                ))
                return valid

            self.message_post(
                body=_(
                    _(
                        "Error validating document distribution:"
                        "\n\n%(code)s - %(message)s",
                        code=code,
                        message=message,
                    )
                )
            )

        return valid

    @api.model
    def _document_distribution(self):
        # A SEFAZ limita duramente a DistribuiçãoDFe: consultas seguidas
        # demais (ou repetidas sem haver documento novo) devolvem
        # "656 - Rejeicao: Consumo Indevido" e BLOQUEIAM O CNPJ por uma
        # hora -- o bloqueio é do CNPJ no serviço da SEFAZ, não deste
        # sistema, então atinge qualquer outro software que a empresa
        # use. O laço abaixo consulta até zerar a fila, e numa primeira
        # carga (NSU 0) isso são dezenas de chamadas em segundos: o
        # padrão exato que a SEFAZ pune. Daí as três proteções: parar no
        # 656 registrando o bloqueio, pausa entre chamadas e teto de
        # requisições por execução.
        now = fields.Datetime.now()

        # Bloqueio de verdade, imposto pela SEFAZ: insistir só estende a
        # punição, e a consulta falharia de qualquer jeito. Não há escape
        # aqui de propósito.
        if self.gestum_blocked_until and self.gestum_blocked_until > now:
            self.message_post(body=_(
                "Consulta não realizada: a SEFAZ bloqueou este CNPJ por "
                "consumo indevido até %(until)s.",
                until=self.gestum_blocked_until,
            ))
            return

        # Trava preventiva: a SEFAZ pune repetir a consulta enquanto não
        # houver documento novo -- bastam duas seguidas para bloquear o
        # CNPJ por uma hora (confirmado ao vivo). É o cenário do usuário
        # que consulta, não vem nada, e clica de novo para conferir. Aqui
        # a consulta é impedida ANTES de sair, mas com escape consciente:
        # quem sabe que há documento esperando marca a opção e assume.
        if (
            self.gestum_next_query_after
            and self.gestum_next_query_after > now
            and not self.gestum_force_next_query
        ):
            if self.env.context.get("gestum_dfe_from_cron"):
                # No cron não existe alguém para ler um aviso: apenas
                # pula, sem sujar o histórico a cada execução.
                return
            raise UserError(_(
                "A última consulta não trouxe documento novo. A SEFAZ exige "
                "aguardar até %(until)s antes de repetir, e consultar antes "
                "disso bloqueia este CNPJ por uma hora — inclusive para "
                "qualquer outro sistema da empresa.\n\n"
                "Se você tem certeza de que há documento novo esperando, "
                "marque \"Consultar mesmo assim\" no registro e consulte "
                "novamente.",
                until=self.gestum_next_query_after,
            ))

        if self.gestum_force_next_query:
            # Consome a autorização: vale para uma consulta só, para que
            # o escape não vire o comportamento padrão sem ninguém notar.
            self.gestum_force_next_query = False
            self.message_post(body=_(
                "Consulta forçada dentro do intervalo de proteção, por "
                "decisão do usuário."
            ))

        requests_left = self.MAX_REQUESTS_PER_RUN
        maxNSU = ""
        while maxNSU != self.last_nsu:
            if requests_left <= 0:
                self.message_post(body=_(
                    "Consulta interrompida no limite de %(max)s requisições "
                    "por execução, para não disparar o bloqueio por consumo "
                    "indevido da SEFAZ. Rode novamente para continuar de "
                    "onde parou (NSU %(nsu)s).",
                    max=self.MAX_REQUESTS_PER_RUN,
                    nsu=self.last_nsu,
                ))
                break
            if requests_left < self.MAX_REQUESTS_PER_RUN:
                # Só entre chamadas: a primeira não precisa esperar.
                time.sleep(self.SECONDS_BETWEEN_REQUESTS)
            requests_left -= 1
            try:
                result = self._get_processor().consultar_distribuicao(
                    cnpj_cpf=re.sub("[^0-9]", "", self.company_id.vat),
                    ultimo_nsu=utils.format_nsu(self.last_nsu),
                )
            except Exception as e:
                self.message_post(
                    body=_("Error on searching documents.\n%(error)s", error=e)
                )
                break

            self.write(
                {
                    "last_nsu": result.resposta.ultNSU,
                    "last_query": fields.Datetime.now(),
                }
            )

            if not self.validate_distribution_response(result):
                break

            self._process_distribution(result)

            maxNSU = result.resposta.maxNSU

        # Saiu do laço: ou a fila zerou (NSU alcançou o máximo) ou a
        # consulta parou por limite/erro. Em qualquer dos casos a próxima
        # chamada seria "repetir sem novidade", que é o que a SEFAZ pune.
        self.gestum_next_query_after = fields.Datetime.add(
            fields.Datetime.now(), hours=1
        )

    @api.model
    def _process_distribution(self, result):
        """Method to process the distribution data."""

    @api.model
    def _parse_xml_document(self, document):
        schema_type = document.schema.split("_")[0]
        method = f"parse_{schema_type}"
        if not hasattr(self, method):
            return

        xml = utils.parse_gzip_xml(document.valueOf_)
        return getattr(self, method)(xml)

    @api.model
    def _download_document(self, nfe_key):
        try:
            result = self._get_processor().consultar_distribuicao(
                chave=nfe_key, cnpj_cpf=re.sub("[^0-9]", "", self.company_id.vat)
            )
        except Exception as e:
            self.message_post(
                body=_("Error on searching documents.\n%(error)s", error=e)
            )
            return

        if not self.validate_distribution_response(result):
            return

        return result.resposta.loteDistDFeInt.docZip[0]

    @api.model
    def _cron_search_documents(self):
        # Contexto marcado para que a trava preventiva apenas PULE o
        # registro em vez de levantar erro: no cron não há ninguém para
        # ler o aviso, e um erro aqui apareceria como falha da tarefa.
        self.search([("use_cron", "=", True)]).with_context(
            gestum_dfe_from_cron=True
        ).search_documents()

    def search_documents(self):
        for record in self:
            record._document_distribution()
