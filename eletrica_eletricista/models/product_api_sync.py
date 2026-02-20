import json
import logging
from decimal import Decimal, InvalidOperation

import requests
from requests import RequestException
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

_LOCK_KEY = 1616042


class ProductTemplate(models.Model):
    _inherit = "product.template"

    last_api_sync_at = fields.Datetime(
        string="Última sincronização API",
        readonly=True,
        copy=False,
    )

    @api.model
    def action_sync_products_from_api(self):
        return self.env["product.api.sync"].sudo().sync_products_from_api()

    @api.model
    def sync_products_from_api(self):
        return self.action_sync_products_from_api()


class ProductApiSync(models.AbstractModel):
    _name = "product.api.sync"
    _description = "Serviço de sincronização de produtos via API"

    @api.model
    def sync_products_from_api(self):
        self._acquire_sync_lock()
        try:
            config = self._get_api_config()
            payload = self._fetch_products_payload(config)
            products_data = self._extract_products_from_payload(payload)
            result = self._empty_sync_result()

            if not products_data:
                _logger.info("product_api_sync.no_data")
                self._mark_last_sync()
                return result

            location = self._get_stock_location(config["stock_location_id"])
            for item in products_data:
                with self.env.cr.savepoint():
                    self._process_product_item(item, location, result)

            self._mark_last_sync()
            _logger.info(
                "product_api_sync.completed created=%s updated=%s stock_updated=%s errors=%s",
                result["created"],
                result["updated"],
                result["stock_updated"],
                len(result["errors"]),
            )
            return result
        finally:
            self._release_sync_lock()

    @api.model
    def action_sync_products_from_api(self):
        return self.sync_products_from_api()

    @api.model
    def _empty_sync_result(self):
        return {"created": 0, "updated": 0, "stock_updated": 0, "errors": []}

    @api.model
    def _get_api_config(self):
        params = self.env["ir.config_parameter"].sudo()
        api_url = (params.get_param("eletrica_eletricista.api_url") or "").strip()
        api_key = (params.get_param("eletrica_eletricista.api_key") or "").strip()
        timeout_raw = (params.get_param("eletrica_eletricista.api_timeout") or "30").strip()
        retries_raw = (params.get_param("eletrica_eletricista.api_retries") or "2").strip()
        stock_location_id = (
            params.get_param("eletrica_eletricista.api_stock_location_id") or ""
        ).strip()

        if not api_url:
            raise UserError(_("Parâmetro 'eletrica_eletricista.api_url' não configurado."))
        if not api_key:
            raise UserError(_("Parâmetro 'eletrica_eletricista.api_key' não configurado."))

        try:
            timeout = int(timeout_raw)
            if timeout <= 0:
                raise ValueError
        except ValueError as exc:
            raise UserError(
                _("Parâmetro 'eletrica_eletricista.api_timeout' deve ser inteiro positivo.")
            ) from exc

        try:
            retries = int(retries_raw)
            if retries < 0:
                raise ValueError
        except ValueError as exc:
            raise UserError(
                _("Parâmetro 'eletrica_eletricista.api_retries' deve ser inteiro >= 0.")
            ) from exc

        return {
            "api_url": api_url,
            "api_key": api_key,
            "timeout": timeout,
            "retries": retries,
            "stock_location_id": stock_location_id,
        }

    @api.model
    def _http_session(self, retries):
        session = requests.Session()
        retry = Retry(
            total=retries,
            connect=retries,
            read=retries,
            status=retries,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["GET"]),
            backoff_factor=0.5,
            raise_on_status=False,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    @api.model
    def _fetch_products_payload(self, config):
        headers = {
            "Accept": "application/json",
            "x-api-key": config["api_key"],
        }

        try:
            session = self._http_session(config["retries"])
            response = session.get(
                config["api_url"], headers=headers, timeout=config["timeout"]
            )
            response.raise_for_status()
        except RequestException as exc:
            _logger.exception("product_api_sync.http_error url=%s", config["api_url"])
            raise UserError(
                _("Não foi possível consultar a API de produtos. Erro: %s") % str(exc)
            ) from exc

        try:
            return response.json()
        except ValueError as exc:
            _logger.exception("product_api_sync.invalid_json status=%s", response.status_code)
            raise UserError(
                _("A API retornou JSON inválido. Verifique endpoint e autenticação.")
            ) from exc

    @api.model
    def _extract_products_from_payload(self, payload):
        if isinstance(payload, list):
            return payload

        if isinstance(payload, dict):
            for key in ("results", "data", "items", "products"):
                value = payload.get(key)
                if isinstance(value, list):
                    return value

        raise UserError(
            _(
                "Formato de retorno da API não suportado. "
                "Esperado lista ou objeto com chave results/data/items/products."
            )
        )

    @api.model
    def _process_product_item(self, item, location, result):
        try:
            normalized = self._normalize_product_item(item)
            template = self._upsert_product_template(normalized, result)
            if normalized["qty"] is not None and template.product_variant_id:
                self._set_product_stock(template.product_variant_id, normalized["qty"], location)
                result["stock_updated"] += 1
        except Exception as exc:  # noqa: BLE001
            item_ref = "sem_referencia"
            if isinstance(item, dict):
                item_ref = item.get("sku") or item.get("id") or item_ref
            message = f"Falha ao processar item {item_ref}: {exc}"
            _logger.exception("product_api_sync.item_error ref=%s", item_ref)
            result["errors"].append(message)

    @api.model
    def _upsert_product_template(self, normalized, result):
        template = self.env["product.template"].sudo().search(
            [("default_code", "=", normalized["sku"])],
            limit=1,
        )

        vals = {
            "name": normalized["name"],
            "default_code": normalized["sku"],
            "list_price": normalized["price"],
            "barcode": normalized["barcode"],
            "description_sale": normalized["description"],
            "sale_ok": True,
            "purchase_ok": True,
            "active": True,
        }

        if "detailed_type" in self.env["product.template"]._fields:
            vals["detailed_type"] = "consu"
        elif "type" in self.env["product.template"]._fields:
            vals["type"] = "consu"

        if template:
            template.write(vals)
            result["updated"] += 1
            return template

        result["created"] += 1
        return self.env["product.template"].sudo().create(vals)

    @api.model
    def _normalize_product_item(self, item):
        if not isinstance(item, dict):
            raise ValueError("Item inválido: esperado objeto JSON")

        sku = (item.get("sku") or item.get("default_code") or item.get("code") or "").strip()
        if not sku:
            raise ValueError("SKU ausente no item")

        name = (
            item.get("name")
            or item.get("product_name")
            or item.get("descricao")
            or f"Produto {sku}"
        )

        price = self._to_float(item.get("price") or item.get("list_price") or 0.0, "preço")

        qty = item.get("qty")
        if qty is None:
            qty = item.get("stock_qty")
        if qty is None:
            qty = item.get("estoque")
        if qty is not None:
            qty = self._to_float(qty, "quantidade")

        barcode = (item.get("barcode") or "").strip() or False
        description = item.get("description") or item.get("descricao") or False

        return {
            "sku": sku,
            "name": name,
            "price": price,
            "qty": qty,
            "barcode": barcode,
            "description": description,
        }

    @api.model
    def _to_float(self, value, field_label):
        try:
            return float(Decimal(str(value).replace(",", ".")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError(f"{field_label.capitalize()} inválido(a): {value}") from exc

    @api.model
    def _get_stock_location(self, location_id_raw=None):
        if location_id_raw:
            try:
                location = self.env["stock.location"].sudo().browse(int(location_id_raw))
            except ValueError as exc:
                raise UserError(
                    _(
                        "Parâmetro 'eletrica_eletricista.api_stock_location_id' inválido. "
                        "Informe um ID numérico."
                    )
                ) from exc

            if location.exists():
                return location
            raise UserError(_("Local de estoque com ID %s não encontrado.") % location_id_raw)

        warehouse = self.env["stock.warehouse"].sudo().search([], limit=1)
        if not warehouse:
            raise UserError(_("Nenhum armazém encontrado para atualizar estoque."))
        return warehouse.lot_stock_id

    @api.model
    def _set_product_stock(self, product, target_qty, location):
        quant_model = self.env["stock.quant"].sudo().with_context(inventory_mode=True)
        current_qty = quant_model._get_available_quantity(product, location)
        diff = target_qty - current_qty
        if abs(diff) < 1e-9:
            return

        quant_model._update_available_quantity(product, location, diff)

    @api.model
    def _mark_last_sync(self):
        now_value = fields.Datetime.now()
        self.env["ir.config_parameter"].sudo().set_param(
            "eletrica_eletricista.last_api_sync_at",
            fields.Datetime.to_string(now_value),
        )

    @api.model
    def _acquire_sync_lock(self):
        self.env.cr.execute("SELECT pg_advisory_lock(%s)", (_LOCK_KEY,))

    @api.model
    def _release_sync_lock(self):
        self.env.cr.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_KEY,))

    @api.model
    def action_sync_products_from_api_json(self, raw_json):
        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise UserError(_("JSON fornecido é inválido: %s") % str(exc)) from exc

        products_data = self._extract_products_from_payload(payload)
        return {"count": len(products_data)}
