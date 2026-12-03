import asyncio
import contextlib
import functools
import secrets
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Generator, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from operator import attrgetter
from typing import Any, cast

from advanced_alchemy.base import ModelProtocol
from bitcart import BTC  # type: ignore[attr-defined]
from bitcart.errors import errors
from dishka import AsyncContainer
from fastapi import HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy import Select, insert, select, update
from sqlalchemy.orm import selectinload
from starlette.datastructures import CommaSeparatedStrings

from api import invoices, metrics, models, utils
from api.constants import DEFAULT_SENDMAIL_SUBJECT
from api.db import AsyncSession
from api.exceptions import EmailSendError, ExchangeRateError, RendererUnavailableError
from api.ext import export as export_ext
from api.ext import walletpay
from api.ext.moneyformat import currency_table, round_half_up, to_raw
from api.invoices import FAILED_STATUSES, PAID_STATUSES, InvoiceExceptionStatus, InvoiceStatus
from api.logging import get_exception_details, get_exception_message, get_logger
from api.plugins import SKIP_PAYMENT_METHOD
from api.redis import Redis
from api.schemas.invoices import CreateInvoice, MarkCompleteOptions, MethodUpdateData
from api.schemas.misc import BatchAction
from api.schemas.stores import StoreCheckoutSettings
from api.services.coins import CoinService
from api.services.crud import CRUDAction, CRUDService, StatementTypeT
from api.services.crud.products import ProductService
from api.services.crud.repositories import (
    InvoiceRepository,
    PaymentMethodRepository,
    ProductRepository,
    StoreRepository,
    UserRepository,
    WalletRepository,
)
from api.services.crud.templates import TemplateService
from api.services.email import EmailService
from api.services.ipn_sender import IPNSender
from api.services.notification_manager import NotificationManager
from api.services.payout_manager import PayoutManager
from api.services.plugin_registry import PluginRegistry
from api.services.wallet_data import WalletDataService
from api.settings import Settings
from api.types import TasksBroker
from api.utils.routing import SearchPagination

logger = get_logger(__name__)

type LightningDescriptionGetter = Callable[[], Awaitable[str]]


class InvoiceService(CRUDService[models.Invoice]):
    repository_type = InvoiceRepository

    def __init__(
        self,
        session: AsyncSession,
        container: AsyncContainer,
        payment_method_repository: PaymentMethodRepository,
        store_repository: StoreRepository,
        wallet_repository: WalletRepository,
        user_repository: UserRepository,
        product_repository: ProductRepository,
        product_service: ProductService,
        coin_service: CoinService,
        broker: TasksBroker,
        ipn_sender: IPNSender,
        notification_manager: NotificationManager,
        template_service: TemplateService,
        redis_pool: Redis,
        wallet_data_service: WalletDataService,
        email_service: EmailService,
        plugin_registry: PluginRegistry,
        settings: Settings,
    ) -> None:
        super().__init__(session, container)
        self.payment_method_repository = payment_method_repository
        self.store_repository = store_repository
        self.wallet_repository = wallet_repository
        self.user_repository = user_repository
        self.product_repository = product_repository
        self.product_service = product_service
        self.coin_service = coin_service
        self.broker = broker
        self.ipn_sender = ipn_sender
        self.notification_manager = notification_manager
        self.template_service = template_service
        self.redis_pool = redis_pool
        self.wallet_data_service = wallet_data_service
        self.email_service = email_service
        self.plugin_registry = plugin_registry
        self.settings = settings

    @classmethod
    def apply_pagination_joins(
        cls, pagination: SearchPagination, statement: StatementTypeT, model: type[ModelProtocol]
    ) -> StatementTypeT:
        if model == models.Invoice and isinstance(statement, Select):
            statement = statement.join(  # type: ignore[assignment]
                models.PaymentMethod,
                models.Invoice.id == models.PaymentMethod.invoice_id,
                isouter=True,
            )
        return statement

    @classmethod
    def get_pagination_search_models(cls, model: type[models.Invoice]) -> list[type[ModelProtocol]]:
        if model == models.Invoice:
            return [model, models.PaymentMethod]
        return [model]

    async def prepare_data(self, data: dict[str, Any]) -> dict[str, Any]:
        data = await super().prepare_data(data)
        await self._process_many_to_many_field(data, "payments", self.payment_method_repository)
        return data

    async def prepare_create(self, data: dict[str, Any], user: models.User | None = None) -> dict[str, Any]:
        data = await super().prepare_create(data, user)
        data["status"] = InvoiceStatus.PENDING
        data["exception_status"] = InvoiceExceptionStatus.NONE
        data["sent_amount"] = Decimal("0")
        return data

    async def set_user_id(self, data: dict[str, Any], model: models.Invoice, user: models.User | None = None) -> str | None:
        store = await self.store_repository.get_one(
            id=data.get("store_id", model.store_id), load=[selectinload(models.Store.wallets)]
        )
        data["user_id"] = store.user_id
        return store.user_id

    async def _validate_payment_methods(self, payment_methods: list[str], store_id: str) -> None:
        store = await self.store_repository.get_one(id=store_id, load=[selectinload(models.Store.wallets)])
        store_wallet_ids = {wallet.id for wallet in store.wallets}
        for wallet_id in payment_methods:
            if wallet_id not in store_wallet_ids:
                raise HTTPException(422, f"Wallet {wallet_id} is not connected to store {store_id}")

    async def finalize_create(self, data: dict[str, Any], user: models.User | None = None) -> models.Invoice:
        return await self.create_invoice_flow(data, user)

    @classmethod
    def match_payment(
        self, payments: list[models.PaymentMethod], payment_id: str
    ) -> models.PaymentMethod | None:  # pragma: no cover
        return next((payment for payment in payments if payment.id == payment_id), None)

    @classmethod
    def find_sent_amount_divisibility(
        self, obj_id: str, payments: list[models.PaymentMethod], payment_id: str
    ) -> int | None:  # pragma: no cover
        if not payment_id:
            return None
        method = self.match_payment(payments, payment_id)
        if method:
            return method.divisibility
        logger.error(f"Could not find sent amount divisibility for invoice {obj_id}, payment_id={payment_id}")
        return None

    @classmethod
    def find_sent_price(
        cls, currency: str, sent_amount: Decimal, payments: list[models.PaymentMethod], payment_id: str | None
    ) -> str:
        method = cls.match_payment(payments, payment_id) if payment_id else None
        sent_price = to_raw(sent_amount * method.rate if method else Decimal(0))
        return currency_table.format_decimal(currency, currency_table.round_received(currency, sent_price))

    @staticmethod
    def find_due(method: models.PaymentMethod, status: str, payment_id: str | None, sent_amount: Decimal) -> Decimal:
        if status in PAID_STATUSES or status == InvoiceStatus.REFUNDED:
            return Decimal(0)
        if method.id != payment_id:
            return method.amount
        return max(method.amount - sent_amount, Decimal(0))

    @staticmethod
    def is_confirmation_overdue(invoice: models.Invoice, now: datetime) -> bool:
        checkout_settings = invoice.store.checkout_settings if invoice.store else StoreCheckoutSettings()
        timeout = timedelta(minutes=invoice.expiration + checkout_settings.confirmation_timeout)
        return now > invoice.created + timeout

    @classmethod
    def find_effective_price(
        cls, currency: str, price: Decimal, payments: list[models.PaymentMethod], payment_id: str | None
    ) -> str:
        method_prices = {method.id: method.effective_price for method in payments}
        if payment_id in method_prices:
            return currency_table.format_decimal(currency, method_prices[payment_id])
        unique_prices = set(method_prices.values())
        return currency_table.format_decimal(currency, unique_prices.pop() if len(unique_prices) == 1 else price)

    async def validate(
        self, action: CRUDAction, data: dict[str, Any], model: models.Invoice, user: models.User | None = None
    ) -> None:
        await super().validate(action, data, model, user)
        products = data.get("products", {})
        if isinstance(products, list):
            products = dict.fromkeys(products, 1)
        await self.validate_m2m(models.Product, list(products.keys()), data.get("user_id"))
        payment_methods = data.get("payment_methods")
        if payment_methods is not None:
            if not payment_methods:
                raise HTTPException(422, "Payment methods cannot be empty")
            store_id = data.get("store_id", model.store_id)
            if store_id:
                await self._validate_payment_methods(payment_methods, store_id)

    @staticmethod
    def resolve_currency(currency: str, store: models.Store) -> str:
        return currency or store.default_currency or "USD"

    async def create_invoice_flow(self, data: dict[str, Any], user: models.User | None = None) -> models.Invoice:
        start_time = time.time()
        products = data.pop("products", {})
        if isinstance(products, list):
            products = dict.fromkeys(products, 1)
        payment_methods = data.pop("payment_methods", None)
        store = await self.store_repository.get_one(id=data["store_id"], load=[selectinload(models.Store.wallets)])
        is_store_admin = user is not None and (user.id == store.user_id or user.is_superuser)
        if not store.checkout_settings.allow_anonymous_invoice_creation and not is_store_admin:
            raise HTTPException(403, "Anonymous invoice creation is disabled")
        if not store.wallets:
            raise HTTPException(422, "No wallet linked")
        wallet_ids = payment_methods if payment_methods is not None else [x.id for x in store.wallets]
        data["payment_methods"] = wallet_ids
        if not is_store_admin or not data["expiration"]:
            data["expiration"] = store.checkout_settings.expiration
        data["currency"] = self.resolve_currency(data["currency"], store)
        promocode = data.get("promocode")
        if products:
            await self.validate_stock_levels(products)
        invoice = models.Invoice(**data)
        for key, value in products.items():
            invoice.products_associations.append(models.ProductxInvoice(invoice_id=invoice.id, product_id=key, count=value))
        invoice = await self.create_base(invoice)
        product = None
        if products:
            product = await self.product_repository.get_one(
                id=list(products.keys())[0], load=[selectinload(models.Product.discounts)]
            )
        current_date = utils.time.now()
        discounts = []
        if product:
            discounts = product.discounts
        discounts = list(filter(lambda x: current_date <= x.end_date, discounts))
        await self.session.commit()
        await self.update_invoice_payments(invoice, wallet_ids, discounts, store, product, promocode, start_time)
        return invoice

    async def update_invoice_payments(
        self,
        invoice: models.Invoice,
        wallets_ids: list[str],
        discounts: list[models.Discount],
        store: models.Store,
        product: models.Product | None,
        promocode: str | None,
        start_time: float,
    ) -> None:
        logger.info(f"Started adding invoice payments for invoice {invoice.id}")
        wallets = await self.wallet_repository.get_ordered_wallets(wallets_ids)
        get_lightning_description = functools.cache(
            lambda: asyncio.ensure_future(self.template_service.render_lightning_description(store, invoice, product))
        )
        randomize_selection = store.checkout_settings.randomize_wallet_selection
        if randomize_selection:
            symbols = defaultdict(list)
            for wallet in wallets:
                with contextlib.suppress(Exception):
                    symbol = await self.wallet_data_service.get_wallet_symbol(wallet)
                    symbols[symbol].append(wallet)
            selected_wallets: Sequence[models.Wallet] = [secrets.choice(group) for group in symbols.values()]
        else:
            selected_wallets = wallets

        async def create_timed(wallet: models.Wallet) -> tuple[models.Wallet, float, list[dict[str, Any]] | None]:
            method_start = time.perf_counter()
            result = await self.create_method_for_wallet(
                invoice, wallet, discounts, store, product, promocode, get_lightning_description=get_lightning_description
            )
            return wallet, time.perf_counter() - method_start, result

        results = await asyncio.gather(*(create_timed(wallet) for wallet in selected_wallets))
        db_data = []
        for _, _, result in results:
            if result is not None:
                for method in result:
                    db_data.append({**method, "created": utils.time.now()})
        if db_data:
            await self.session.execute(insert(models.PaymentMethod), db_data)
            await self.session.refresh(invoice, attribute_names=["payments"])
        creation_time = time.time() - start_time
        slowest_info = ""
        if results:
            slowest_wallet, slowest_time, _ = max(results, key=lambda item: item[1])
            slowest_info = f" (slowest: {slowest_wallet.currency.upper()} wallet {slowest_wallet.id} in {slowest_time:.2f}s)"
        logger.info(
            f"Successfully added {len(invoice.payments)} payment methods to invoice {invoice.id} "
            f"in {creation_time:.2f}s{slowest_info}"
        )
        invoice.creation_time = Decimal(creation_time)
        await self.session.flush()

    async def create_payment_method(
        self,
        invoice: models.Invoice,
        wallet: models.Wallet,
        product: models.Product | None,
        store: models.Store,
        discounts: list[models.Discount],
        promocode: str | None,
        *,
        get_lightning_description: LightningDescriptionGetter,
    ) -> list[dict[str, Any]] | None:
        results = []
        method = await self._create_payment_method(
            invoice, wallet, product, store, discounts, promocode, get_lightning_description=get_lightning_description
        )
        if method is not None:
            results.append(method)
        if self._creates_lightning_method(wallet):  # pragma: no cover
            method = await self._create_payment_method(
                invoice,
                wallet,
                product,
                store,
                discounts,
                promocode,
                lightning=True,
                get_lightning_description=get_lightning_description,
            )
            if method is not None:
                results.append(method)
        return results

    def _creates_lightning_method(self, wallet: models.Wallet) -> bool:
        coin_settings = self.coin_service.get_coin_settings(wallet.currency)
        return bool(coin_settings and coin_settings["lightning"] and wallet.lightning_enabled)

    async def create_method_for_wallet(
        self,
        invoice: models.Invoice,
        wallet: models.Wallet,
        discounts: list[models.Discount],
        store: models.Store,
        product: models.Product | None,
        promocode: str | None,
        *,
        get_lightning_description: LightningDescriptionGetter,
    ) -> list[dict[str, Any]] | None:
        try:
            return await self.create_payment_method(
                invoice, wallet, product, store, discounts, promocode, get_lightning_description=get_lightning_description
            )
        except ExchangeRateError as e:
            logger.warning(
                f"Invoice {invoice.id}: skipped payment method {wallet.currency.upper()}: {get_exception_details(e)}"
            )
            return None
        except Exception as e:
            logger.error(
                f"Invoice {invoice.id}: failed creating payment method {wallet.currency.upper()}:\n{get_exception_message(e)}"
            )
            return None

    async def _create_payment_method(
        self,
        invoice: models.Invoice,
        wallet: models.Wallet,
        product: models.Product | None,
        store: models.Store,
        discounts: list[models.Discount],
        promocode: str | None,
        *,
        lightning: bool = False,
        get_lightning_description: LightningDescriptionGetter,
    ) -> dict[str, Any] | None:
        metrics.pending_creation_payment_methods_count.labels(
            currency=wallet.currency, contract=wallet.contract, store=store.id, lightning=lightning
        ).inc()
        try:
            data = await self._create_payment_method_core(
                invoice,
                wallet,
                product,
                store,
                discounts,
                promocode,
                lightning=lightning,
                get_lightning_description=get_lightning_description,
            )
        finally:
            metrics.pending_creation_payment_methods_count.labels(
                currency=wallet.currency, contract=wallet.contract, store=store.id, lightning=lightning
            ).dec()
        if isinstance(data, dict):
            data["meta"] = data.pop("metadata", {})
            data["wallet_info"] = data.pop("wallet", None)
            transaction_speed = (
                wallet.transaction_speed if wallet.transaction_speed is not None else store.checkout_settings.transaction_speed
            )
            data["required_confirmations"] = 0 if data["lightning"] else transaction_speed
        return data

    async def _create_payment_method_core(
        self,
        invoice: models.Invoice,
        wallet: models.Wallet,
        product: models.Product | None,
        store: models.Store,
        discounts: list[models.Discount],
        promocode: str | None,
        *,
        lightning: bool = False,
        get_lightning_description: LightningDescriptionGetter,
    ) -> dict[str, Any] | None:
        coin = await self.coin_service.get_coin(
            wallet.currency, {"xpub": wallet.xpub, "contract": wallet.contract, **wallet.additional_xpub_data}
        )
        method = await self.plugin_registry.apply_filters(
            "pre_create_payment_method", None, coin, invoice, wallet, product, store, discounts, promocode, lightning
        )
        if method is SKIP_PAYMENT_METHOD:  # pragma: no cover
            return None
        if method is not None:  # pragma: no cover
            return method
        symbol = await self.wallet_data_service.get_wallet_symbol(wallet, coin)
        divisibility = await self.wallet_data_service.get_divisibility(wallet, coin)
        rate = await self.wallet_data_service.get_rate(wallet, invoice.currency, store=store)
        effective_price, discount = self.match_discount(invoice.price, wallet, invoice, discounts, promocode)
        price = currency_table.round_requested(wallet.currency, effective_price / rate, divisibility=divisibility)
        request_price = price
        if getattr(coin, "support_underpaid", True) and not lightning:
            underpaid_ratio = 1 - Decimal(store.checkout_settings.underpaid_percentage) / 100
            request_price = currency_table.round_requested(
                wallet.currency, effective_price * underpaid_ratio / rate, divisibility=divisibility
            )
        network_fee = Decimal(0)
        if request_price and store.checkout_settings.include_network_fee and not lightning:
            try:
                fee = await self.determine_network_fee(coin, wallet, invoice, store, divisibility)
            except Exception as e:
                logger.warning(
                    f"Invoice {invoice.id}: network fee of {wallet.currency.upper()} set to 0: {get_exception_details(e)}"
                )
                fee = Decimal(0)
            network_fee = currency_table.round_requested(wallet.currency, fee, divisibility=divisibility)
            request_price += network_fee
            price += network_fee
        method = await self.plugin_registry.apply_filters(
            "create_payment_method",
            None,
            wallet,
            coin,
            request_price,
            invoice,
            product,
            store,
            lightning,
            get_lightning_description,
        )
        if method is SKIP_PAYMENT_METHOD:  # pragma: no cover
            return None
        # set defaults
        data: dict[str, Any] = {
            "currency": wallet.currency,
            "metadata": {},
            "rhash": None,
            "node_id": None,
            "recommended_fee": Decimal(0),
            "lightning": lightning,
        }
        if method is not None:  # pragma: no cover
            # Must set payment_address, payment_url, lookup_field
            data.update(method)
        else:
            method = coin.add_request
            if lightning:  # pragma: no cover
                try:
                    await coin.node_id
                    method = coin.add_invoice
                except errors.LightningUnsupportedError:  # type: ignore[misc]
                    return None
            recommended_fee = (
                await coin.server.recommended_fee(store.checkout_settings.recommended_fee_target_blocks)
                if not lightning
                else 0
            )
            recommended_fee = 0 if recommended_fee is None else recommended_fee  # if no rate available, disable it
            data["recommended_fee"] = round_half_up(
                Decimal(recommended_fee) / 1000, 2
            )  # convert to sat/byte, two decimal places
            description = await get_lightning_description() if lightning else (product.name if product else "")
            data_got = await method(request_price, description=description, expire=invoice.expiration)
            data["payment_address"] = data_got["address"] if not lightning else data_got["lightning_invoice"]
            data["payment_url"] = data_got["URI"] if not lightning else data_got["lightning_invoice"]
            if data["payment_url"] is None:
                data["payment_url"] = data["payment_address"]
            data["node_id"] = await coin.node_id if lightning else None
            data["rhash"] = data_got["rhash"] if lightning else None
            data["lookup_field"] = data_got["request_id"] if "request_id" in data_got else data["payment_address"]
        if request_price != price:
            data["payment_url"] = await coin.server.modifypaymenturl(data["payment_url"], price, divisibility)
        payment_id = utils.common.unique_id()
        return await self.plugin_registry.apply_filters(
            "post_create_payment_method",
            dict(
                id=payment_id,
                invoice_id=invoice.id,
                wallet_id=wallet.id,
                amount=price,
                network_fee=network_fee,
                effective_price=effective_price,
                rate=rate,
                discount=discount.id if discount else None,
                applied_discount={"name": discount.name, "percent": discount.percent} if discount else None,
                confirmations=0,
                label=wallet.label,
                hint=wallet.hint,
                contract=wallet.contract,
                symbol=symbol,
                divisibility=divisibility,
                wallet=self.get_payment_wallet(coin, wallet, invoice, payment_id, data["payment_url"], lightning),
                **data,
            ),
            invoice,
            wallet,
            product,
            store,
            discounts,
            promocode,
        )

    def get_payment_wallet(
        self,
        coin: BTC,
        wallet: models.Wallet,
        invoice: models.Invoice,
        payment_id: str,
        payment_url: str,
        lightning: bool,
    ) -> dict[str, Any]:
        network = None
        if not lightning:
            coin_settings = self.coin_service.get_coin_settings(wallet.currency) or {}
            network = walletpay.get_network(coin.coin_name, coin_settings.get("network", ""), payment_url)
        return {
            "network": network,
            "sender_address_required": not lightning and coin.is_eth_based and coin.coin_name != "XMR",
            "links": walletpay.get_links(network, f"{self.settings.checkout_url}/i/{invoice.id}?method={payment_id}"),
        }

    @staticmethod
    def match_discount(
        price: Decimal,
        wallet: models.Wallet,
        invoice: models.Invoice,
        discounts: list[models.Discount],
        promocode: str | None,
    ) -> tuple[Decimal, models.Discount | None]:
        discount: models.Discount | None = None
        if discounts:
            try:
                discount = max(
                    filter(
                        lambda x: (
                            (not x.currencies or wallet.currency in CommaSeparatedStrings(x.currencies))
                            and (promocode == x.promocode or not x.promocode)
                        ),
                        discounts,
                    ),
                    key=attrgetter("percent"),
                )
                logger.info(f"Payment method {wallet.currency} of invoice {invoice.id}: matched discount {discount.id}")
                price -= price * (Decimal(discount.percent) / Decimal(100))
            except ValueError:  # no matched discounts
                pass
        return price, discount

    async def determine_network_fee(
        self, coin: BTC, wallet: models.Wallet, invoice: models.Invoice, store: models.Store, divisibility: int
    ) -> Decimal:  # pragma: no cover
        if not coin.is_eth_based:
            return Decimal(await coin.server.get_default_fee(100))  # 100 bytes
        if coin.coin_name == "XMR":
            return Decimal(await coin.server.get_default_fee(1500))  # 1500 bytes
        address = await coin.server.getaddress()
        tx = await PayoutManager.prepare_tx(coin, wallet, address, Decimal(0), divisibility)
        fee = Decimal(await coin.server.get_default_fee(tx))
        if wallet.contract:
            coin_no_contract = await self.coin_service.get_coin(
                wallet.currency, {"xpub": wallet.xpub, **wallet.additional_xpub_data}
            )
            # rate from network currency to invoice currency
            rate_no_contract = await self.wallet_data_service.get_rate(
                wallet, invoice.currency, coin=coin_no_contract, store=store
            )
            # rate from contract currency to invoice currency
            rate_from_base = await self.wallet_data_service.get_rate(wallet, invoice.currency, store=store)
            # convert from contract to invoice currency, then back to contract currency
            return (fee * rate_no_contract) / rate_from_base
        return fee

    @staticmethod
    def get_methods_inds(
        methods: list[models.PaymentMethod],
    ) -> Generator[tuple[int | None, models.PaymentMethod]]:
        currencies: dict[str, int] = defaultdict(int)
        met: dict[str, int] = defaultdict(int)
        for item in methods:
            if not item.label and not item.lightning:  # custom label not counted
                currencies[item.symbol] += 1
        for item in methods:
            if not item.label and not item.lightning:
                met[item.symbol] += 1
            index = met[item.symbol] if currencies[item.symbol] > 1 else None
            yield index, item

    async def update_confirmations(
        self,
        invoice: models.Invoice,
        method: models.PaymentMethod,
        *,
        confirmations: int,
        tx_hashes: list[str] | None = None,
        sent_amount: Decimal = Decimal(0),
        tx_amounts: dict[str, str] | None = None,
    ) -> None:
        if tx_hashes is None:
            tx_hashes = []
        method.update(confirmations=confirmations)
        status = invoice.status
        if confirmations >= 1:
            status = InvoiceStatus.CONFIRMED
        if confirmations >= method.required_confirmations:
            status = InvoiceStatus.COMPLETE
        await self.update_status(invoice, status, method, tx_hashes, sent_amount, tx_amounts=tx_amounts)

    async def update_status(
        self,
        invoice: models.Invoice,
        status: str,
        method: models.PaymentMethod | None = None,
        tx_hashes: list[str] | None = None,
        sent_amount: Decimal = Decimal(0),
        set_exception_status: str | None = None,
        tx_amounts: dict[str, str] | None = None,
    ) -> bool:
        # load it in current session to apply updates
        invoice = await self.merge_object(invoice)
        method = await self.session.merge(method) if method else None
        if tx_hashes is None:
            tx_hashes = []
        if tx_amounts is None:
            tx_amounts = {}
        tx_amounts = {tx_hash: tx_amounts[tx_hash] for tx_hash in tx_hashes if tx_hash in tx_amounts}
        if (
            status == InvoiceStatus.PENDING
            and invoice.status == InvoiceStatus.PENDING
            and method
            and sent_amount > 0
            and (not invoice.payment_id or invoice.payment_id == method.id)
        ):
            method.update(is_used=True)
            invoice.update(
                paid_currency=method.get_name(),
                discount=method.discount,
                tx_hashes=tx_hashes,
                tx_amounts=tx_amounts,
                sent_amount=sent_amount,
                exception_status=InvoiceExceptionStatus.PAID_PARTIAL,
            )
            await self.session.commit()
            await self.process_notifications(invoice)
        if (
            invoice.status != status
            and status != InvoiceStatus.PENDING
            and (invoice.status != InvoiceStatus.COMPLETE or status == InvoiceStatus.REFUNDED)
        ):
            log_text = f"Updating status of invoice {invoice.id}"
            if method:
                full_method_name = method.get_name()
                if (not invoice.payment_id or invoice.payment_id == method.id) and status in [
                    InvoiceStatus.PAID,
                    InvoiceStatus.CONFIRMED,
                    InvoiceStatus.COMPLETE,
                ]:
                    exception_status = (
                        InvoiceExceptionStatus.PAID_OVER
                        if sent_amount > method.amount and not method.lightning
                        else InvoiceExceptionStatus.NONE
                    )
                    kwargs: dict[str, Any] = {
                        "paid_currency": full_method_name,
                        "discount": method.discount,
                        "tx_hashes": tx_hashes,
                        "tx_amounts": tx_amounts,
                        "sent_amount": sent_amount,
                        "exception_status": exception_status,
                    }
                    if not invoice.paid_date:
                        kwargs["paid_date"] = utils.time.now()
                    method.update(is_used=True)
                    invoice.update(**kwargs)
                log_text += f" with payment method {full_method_name}"
            logger.info(f"{log_text} to {status}")
            kwargs = {"status": status}
            if set_exception_status:
                kwargs["exception_status"] = set_exception_status
            invoice.update(**kwargs)
            if status == InvoiceStatus.COMPLETE:
                await self.product_service.update_stock_levels(invoice)
            await self.session.commit()
            await self.process_notifications(invoice)
            return True

        return False

    @classmethod
    def prepare_websocket_response(cls, invoice: models.Invoice) -> dict[str, Any]:
        return {
            "status": invoice.status,
            "exception_status": invoice.exception_status,
            "sent_amount": currency_table.format_decimal(
                "",
                invoice.sent_amount,
                divisibility=cls.find_sent_amount_divisibility(invoice.id, invoice.payments, cast(str, invoice.payment_id)),
            ),
            "paid_currency": invoice.paid_currency,
            "payment_id": invoice.payment_id,
        }

    async def process_notifications(self, invoice: models.Invoice) -> None:
        await utils.redis.publish_message(self.redis_pool, f"invoice:{invoice.id}", self.prepare_websocket_response(invoice))
        await self.invoice_notification(invoice, invoice.status)

    async def invoice_notification(self, invoice: models.Invoice, status: str) -> None:
        await self.plugin_registry.run_hook("invoice_status", invoice, status)
        await self.ipn_sender.send_invoice_ipn(invoice, status)
        if status == InvoiceStatus.COMPLETE:
            logger.info(f"Invoice {invoice.id} complete, sending notifications...")
            await self.plugin_registry.run_hook("invoice_complete", invoice)
            store = invoice.store
            try:
                notification = await self.template_service.render_notification(store, invoice)
                try:
                    await self.notification_manager.queue(store.id, notification.text)
                except Exception as e:
                    logger.error(f"Invoice {invoice.id}: failed to queue the store notification: {get_exception_message(e)}")
                if invoice.products and invoice.buyer_email and self.email_service.is_enabled(store.email_settings):
                    await self._email_buyer(invoice, store, invoice.buyer_email)
            except RendererUnavailableError as e:
                logger.error(f"Invoice {invoice.id}: failed to render the notifications: {get_exception_details(e)}")

    async def _email_buyer(self, invoice: models.Invoice, store: models.Store, buyer_email: str) -> None:
        message = await self.template_service.render_order_email(store, invoice)
        message = await self.plugin_registry.apply_filters(
            "order_email_message", message, invoice, store, invoice.products_associations
        )
        logger.debug(f"Invoice {invoice.id} email notification: rendered final template:\n{message.text}")
        await self.plugin_registry.run_hook("invoice_email", invoice, message)
        owner_hosts = await self.user_repository.get_allowed_internal_hosts(store.user_id)
        try:
            await self.email_service.for_store(store, owner_hosts).send(
                buyer_email, DEFAULT_SENDMAIL_SUBJECT, message.text, html=message.is_html
            )
        except EmailSendError as e:
            logger.warning(f"Invoice {invoice.id}: failed to email the buyer: {get_exception_message(e)}")

    @property
    def supported_batch_actions(self) -> list[str]:
        return super().supported_batch_actions + ["mark_complete", "mark_invalid"]

    async def process_mark_complete(self, settings: BatchAction, user: models.User) -> None:
        options_list: list[dict[str, Any]]
        if isinstance(settings.options, list):
            if len(settings.options) != len(settings.ids):
                raise HTTPException(
                    422,
                    f"When options is a list, it must have the same length as ids. "
                    f"Got {len(settings.options)} options for {len(settings.ids)} invoices.",
                )
            options_list = settings.options
        else:
            options_data = settings.options or {}
            options_list = [options_data] * len(settings.ids)
        for invoice_id, options_data in zip(settings.ids, options_list, strict=False):
            mark_complete_options = MarkCompleteOptions(**options_data)
            invoice = await self.get(invoice_id, user)
            method: models.PaymentMethod | None = None
            if mark_complete_options.payment_method_id:
                method = self.match_payment(invoice.payments, mark_complete_options.payment_method_id)
                if not method:
                    raise HTTPException(
                        422,
                        f"Payment method {mark_complete_options.payment_method_id} not found for invoice {invoice_id}",
                    )
            else:
                method = invoice.payments[0] if invoice.payments else None
            if not method:
                continue
            tx_amounts = mark_complete_options.tx_amounts
            tx_hashes = mark_complete_options.tx_hashes or list(tx_amounts or {})
            sent_amount = mark_complete_options.sent_amount
            if sent_amount is None:
                sent_amount = sum(tx_amounts.values(), Decimal(0)) if tx_amounts else method.amount
            if tx_amounts is None:
                tx_amounts = {tx_hashes[0]: sent_amount} if len(tx_hashes) == 1 else {}
            await self.update_status(
                invoice,
                invoices.InvoiceStatus.COMPLETE,
                method,
                tx_hashes,
                sent_amount,
                tx_amounts={tx_hash: str(amount) for tx_hash, amount in tx_amounts.items()},
            )

    async def process_batch_action(self, settings: BatchAction, user: models.User, **kwargs: Any) -> bool:
        if settings.command == "mark_complete":
            await self.process_mark_complete(settings, user)
            return True
        if settings.command == "mark_invalid":
            await self.update_many(
                update(models.Invoice).values({"status": invoices.InvoiceStatus.INVALID}),
                settings.ids,
                user,
            )
            return True
        return await super().process_batch_action(settings, user, **kwargs)

    async def validate_stock_levels(self, products: dict[str, int]) -> None:
        quantities = await self.product_repository.get_quantities(products)
        for product_id, product_name, quantity in quantities:
            if quantity != -1 and quantity < products[product_id]:
                raise HTTPException(
                    422,
                    f"Product {product_name} only has {quantity} items left in stock, requested {products[product_id]}."
                    " Please refresh your page and re-fill your cart from scratch",
                )

    async def get_or_create_invoice_by_order_id(
        self, order_id: str, data: CreateInvoice, user: models.User | None = None
    ) -> models.Invoice:
        if not data.currency:
            store = await self.store_repository.get_one(id=data.store_id)
            data.currency = self.resolve_currency(data.currency, store)
        item = await self.get_or_none(
            None,
            statement=select(models.Invoice)
            .where(models.Invoice.order_id == order_id)
            .where(models.Invoice.price == data.price)
            .where(models.Invoice.currency == data.currency)
            .where(models.Invoice.store_id == data.store_id)
            .where(models.Invoice.status.not_in([*FAILED_STATUSES, InvoiceStatus.REFUNDED]))
            .order_by(models.Invoice.created)
            .limit(1),
        )
        if not item:
            data.order_id = order_id
            item = await self.create(data, user)
        return item

    async def export_invoices(
        self,
        pagination: SearchPagination,
        request: Request,
        response: Response,
        export_format: str,
        add_payments: bool,
        all_users: bool,
        user: models.User,
    ) -> Any:
        # always full list for export
        pagination.limit = -1
        pagination.offset = 0
        query = select(models.Invoice).where(models.Invoice.status == InvoiceStatus.COMPLETE)
        if not all_users:
            query = query.where(models.Invoice.user_id == user.id)
        data, _ = await self.paginated_list_and_count(request, pagination, statement=query)
        export_data = list(export_ext.db_to_json(data, add_payments))
        now = utils.time.now()
        filename = now.strftime(f"bitcart-export-%Y%m%d-%H%M%S.{export_format}")
        headers = {"Content-Disposition": f"attachment; filename={filename}"}
        response.headers.update(headers)
        if export_format == "json":
            return export_data
        return StreamingResponse(
            iter([export_ext.json_to_csv(export_data).getvalue()]),
            media_type="application/csv",
            headers=headers,
        )

    async def update_payment_details(self, invoice_id: str, data: MethodUpdateData) -> bool:
        item = await self.get(invoice_id)
        if item.status != InvoiceStatus.PENDING:
            raise HTTPException(422, "Can't update details for paid invoice")
        found_payment: models.PaymentMethod | None = None
        for payment in item.payments:
            if payment.id == data.id:
                found_payment = payment
                break
        if found_payment is None:
            raise HTTPException(404, "No such payment method found")
        if found_payment.user_address is not None:
            raise HTTPException(422, "Can't update payment address once set")
        fetch_data = await self.payment_method_repository.get_info_by_id(found_payment.id)
        if not fetch_data:
            raise HTTPException(404, "No such payment method found")
        method, wallet = fetch_data
        coin = await self.coin_service.get_coin(
            method.currency, {"xpub": wallet.xpub, "contract": method.contract, **wallet.additional_xpub_data}
        )
        try:
            data.address = await coin.server.normalizeaddress(data.address)
        except Exception:
            raise HTTPException(422, "Invalid address") from None
        if not await coin.server.setrequestaddress(method.lookup_field, data.address):
            raise HTTPException(422, "Invalid address")
        await self.plugin_registry.run_hook("invoice_payment_address_set", item, method, data.address)
        method.update(user_address=data.address)
        return True
