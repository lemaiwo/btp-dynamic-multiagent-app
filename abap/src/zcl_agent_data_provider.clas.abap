"! The data provider logic of ZAGENT_DATA_SRV: reads the Gateway request,
"! leaves the work to ZCL_AGENT_DATA_SERVICE and answers errors as business
"! exceptions with the fixed texts of message class ZAGENT_DATA. The service's
"! data provider class delegates here and holds no logic of its own.
CLASS zcl_agent_data_provider DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    "! @parameter io_service | Test seam; a new service when not supplied
    METHODS constructor
      IMPORTING io_service TYPE REF TO zcl_agent_data_service OPTIONAL.

    "! GET on an entity set (/IWBEP/IF_MGW_APPL_SRV_RUNTIME~GET_ENTITYSET).
    METHODS read_set
      IMPORTING iv_entity_set_name      TYPE string
                io_tech_request_context TYPE REF TO /iwbep/if_mgw_req_entityset
      EXPORTING er_entityset            TYPE REF TO data
                es_response_context     TYPE /iwbep/if_mgw_appl_srv_runtime=>ty_s_mgw_response_context
      RAISING   /iwbep/cx_mgw_busi_exception
                /iwbep/cx_mgw_tech_exception.

    "! GET on one entity by key (/IWBEP/IF_MGW_APPL_SRV_RUNTIME~GET_ENTITY).
    METHODS read_entity
      IMPORTING iv_entity_set_name      TYPE string
                io_tech_request_context TYPE REF TO /iwbep/if_mgw_req_entity
      EXPORTING er_entity               TYPE REF TO data
      RAISING   /iwbep/cx_mgw_busi_exception
                /iwbep/cx_mgw_tech_exception.

    "! A function import (/IWBEP/IF_MGW_APPL_SRV_RUNTIME~EXECUTE_ACTION).
    METHODS call_function
      IMPORTING iv_action_name TYPE string
                it_parameter   TYPE /iwbep/t_mgw_name_value_pair
      EXPORTING er_data        TYPE REF TO data
      RAISING   /iwbep/cx_mgw_busi_exception
                /iwbep/cx_mgw_tech_exception.

  PRIVATE SECTION.
    DATA mo_service TYPE REF TO zcl_agent_data_service.

    METHODS options_of
      IMPORTING io_context        TYPE REF TO /iwbep/if_mgw_req_entityset
      RETURNING VALUE(rs_options) TYPE zcl_agent_data_service=>ty_options
      RAISING   /iwbep/cx_mgw_busi_exception
                /iwbep/cx_mgw_tech_exception.

    METHODS raise_business
      IMPORTING ix_error TYPE REF TO zcx_agent_data
      RAISING   /iwbep/cx_mgw_busi_exception.

ENDCLASS.


CLASS zcl_agent_data_provider IMPLEMENTATION.

  METHOD constructor.
    mo_service = COND #( WHEN io_service IS BOUND THEN io_service ELSE NEW #( ) ).
  ENDMETHOD.

  METHOD read_set.
    TRY.
        DATA(ls_options) = options_of( io_tech_request_context ).
        DATA(ls_result) = mo_service->read_set(
          iv_entity_set = iv_entity_set_name
          is_options    = ls_options ).
      CATCH zcx_agent_data INTO DATA(lx_error).
        raise_business( lx_error ).
    ENDTRY.
    er_entityset = ls_result-data.
    IF io_tech_request_context->has_inlinecount( ) = abap_true.
      es_response_context-inlinecount = |{ ls_result-count }|.
    ENDIF.
    IF io_tech_request_context->has_count( ) = abap_true.
      es_response_context-count = |{ ls_result-count }|.
    ENDIF.
  ENDMETHOD.

  METHOD read_entity.
    FIELD-SYMBOLS <lt_table> TYPE STANDARD TABLE.
    FIELD-SYMBOLS <ls_row> TYPE any.
    FIELD-SYMBOLS <ls_entity> TYPE any.
    DATA lt_keys TYPE zcl_agent_data_query=>tt_key_values.

    lt_keys = VALUE #( FOR ls_key IN io_tech_request_context->get_keys( )
                       ( name = ls_key-name value = ls_key-value ) ).
    TRY.
        DATA(ls_result) = mo_service->read_entity(
          iv_entity_set = iv_entity_set_name
          it_keys       = lt_keys ).
      CATCH zcx_agent_data INTO DATA(lx_error).
        raise_business( lx_error ).
    ENDTRY.
    ASSIGN ls_result-data->* TO <lt_table>.
    READ TABLE <lt_table> ASSIGNING <ls_row> INDEX 1.
    IF sy-subrc = 0.
      CREATE DATA er_entity LIKE <ls_row>.
      ASSIGN er_entity->* TO <ls_entity>.
      <ls_entity> = <ls_row>.
    ENDIF.
  ENDMETHOD.

  METHOD call_function.
    DATA lt_parameters TYPE zcl_agent_data_function=>tt_name_values.
    lt_parameters = VALUE #( FOR ls_parameter IN it_parameter
                             ( name = ls_parameter-name value = ls_parameter-value ) ).
    TRY.
        er_data = mo_service->call_function(
          iv_function_import = iv_action_name
          it_parameters      = lt_parameters ).
      CATCH zcx_agent_data INTO DATA(lx_error).
        raise_business( lx_error ).
    ENDTRY.
  ENDMETHOD.

  METHOD options_of.
    rs_options-where = io_context->get_osql_where_clause_convert( ).
    rs_options-select = VALUE #( FOR ls_select IN io_context->get_select( )
                                 ( CONV string( ls_select ) ) ).
    rs_options-orderby = VALUE #( FOR ls_order IN io_context->get_orderby( )
                                  ( fieldname  = ls_order-property
                                    descending = xsdbool( to_lower( ls_order-order ) = `desc` ) ) ).
    TRY.
        rs_options-top = io_context->get_top( ).
      CATCH cx_sy_conversion_error.
        CLEAR rs_options-top.
    ENDTRY.
    rs_options-skip = io_context->get_skip( ).
    rs_options-with_count = xsdbool( io_context->has_inlinecount( ) = abap_true
                                     OR io_context->has_count( ) = abap_true ).
  ENDMETHOD.

  METHOD raise_business.
    DATA lv_status TYPE /iwbep/mgw_http_status_code.
    lv_status = SWITCH #( ix_error->if_t100_message~t100key-msgno
                  WHEN '002' OR '003' THEN /iwbep/cx_mgw_busi_exception=>gcs_http_status_codes-forbidden
                  WHEN '007' OR '011' THEN /iwbep/cx_mgw_busi_exception=>gcs_http_status_codes-not_found
                  ELSE /iwbep/cx_mgw_busi_exception=>gcs_http_status_codes-bad_request ).
    RAISE EXCEPTION TYPE /iwbep/cx_mgw_busi_exception
      EXPORTING textid            = /iwbep/cx_mgw_busi_exception=>business_error_unlimited
                previous          = ix_error
                http_status_code  = lv_status
                message_unlimited = ix_error->get_text( ).
  ENDMETHOD.

ENDCLASS.
