CLASS ltc_model DEFINITION FINAL FOR TESTING
  DURATION SHORT RISK LEVEL HARMLESS.

  PRIVATE SECTION.
    CLASS-DATA go_env TYPE REF TO if_osql_test_environment.
    DATA mo_model TYPE REF TO /iwbep/if_mgw_odata_model.

    CLASS-METHODS class_setup.
    CLASS-METHODS class_teardown.
    METHODS setup RAISING cx_static_check.

    "! The 'sap' annotations the model holds for one item (entity set, function import).
    METHODS sap_annotations
      IMPORTING iv_entity_id     TYPE /iwbep/if_mgw_med_odata_types=>ty_e_med_entity_id
      RETURNING VALUE(rt_values) TYPE /iwbep/if_mgw_med_odata_types=>ty_t_med_annotation_vs.

    METHODS entity_type_and_set FOR TESTING RAISING cx_static_check.
    METHODS hidden_field_not_in_model FOR TESTING RAISING cx_static_check.
    METHODS table_function_complex_type FOR TESTING RAISING cx_static_check.
    METHODS flat_function_complex_type FOR TESTING RAISING cx_static_check.
    METHODS function_import_parameters FOR TESTING RAISING cx_static_check.
    METHODS unmappable_object_is_logged FOR TESTING RAISING cx_static_check.
    METHODS last_modified_follows_list FOR TESTING RAISING cx_static_check.
    METHODS later_base_wins FOR TESTING RAISING cx_static_check.
    METHODS stamp_is_the_floor FOR TESTING RAISING cx_static_check.
    METHODS empty_list_keeps_the_stamp FOR TESTING RAISING cx_static_check.
    METHODS rows_without_change_date FOR TESTING RAISING cx_static_check.
    METHODS set_carries_purpose_as_label FOR TESTING RAISING cx_static_check.
    METHODS func_carries_purpose_as_label FOR TESTING RAISING cx_static_check.
ENDCLASS.


CLASS ltc_model IMPLEMENTATION.

  METHOD class_setup.
    go_env = cl_osql_test_environment=>create(
      i_dependency_list = VALUE #( ( 'ZAGENT_DATA_OBJ' ) ( 'ZAGENT_DATA_FLD' ) ( 'ZAGENT_DATA_LOG' ) ) ).
  ENDMETHOD.

  METHOD class_teardown.
    go_env->destroy( ).
  ENDMETHOD.

  METHOD setup.
    go_env->clear_doubles( ).
    DATA lt_obj TYPE STANDARD TABLE OF zagent_data_obj WITH EMPTY KEY.
    lt_obj = VALUE #(
      ( object_name = 'SCARR' object_type = 'TABL' enabled = abap_true changed_at = '20991231120000'
        purpose = 'Airlines and their currency' )
      ( object_name = 'T000' object_type = 'TABL' enabled = abap_true )
      ( object_name = 'MONTH_NAMES_GET' object_type = 'FUNC' enabled = abap_true
        purpose = 'Month names in one language' )
      ( object_name = 'TH_USER_INFO' object_type = 'FUNC' enabled = abap_true )
      ( object_name = 'ZAGENT_NO_SUCH_TABLE' object_type = 'TABL' enabled = abap_true )
      ( object_name = 'ZAGENT_NO_SUCH_MODULE' object_type = 'FUNC' enabled = abap_true )
      ( object_name = 'SFLIGHT' object_type = 'TABL' enabled = abap_false ) ).
    go_env->insert_test_data( lt_obj ).
    DATA lt_fld TYPE STANDARD TABLE OF zagent_data_fld WITH EMPTY KEY.
    lt_fld = VALUE #( ( object_name = 'SCARR' fieldname = 'CARRNAME' exposed = abap_true field_label = 'Airline' ) ).
    go_env->insert_test_data( lt_fld ).
    mo_model = NEW /iwbep/cl_mgw_odata_model( ).
    NEW zcl_agent_data_model( mo_model )->define( ).
  ENDMETHOD.

  METHOD sap_annotations.
    " read only: create_annotation( ) would add an empty container
    DATA(lt_entities) = CAST /iwbep/if_mgw_odata_re_model( mo_model )->get_public_annotations( ).
    READ TABLE lt_entities INTO DATA(ls_entity) WITH KEY entity_id-uuid = iv_entity_id.
    IF sy-subrc <> 0.
      RETURN.
    ENDIF.
    READ TABLE ls_entity-annotations INTO DATA(ls_annotation) WITH KEY namespace = 'sap'.
    IF sy-subrc = 0.
      rt_values = ls_annotation-valueset.
    ENDIF.
  ENDMETHOD.

  METHOD entity_type_and_set.
    DATA(lo_type) = mo_model->get_entity_type( 'SCARR' ).
    cl_abap_unit_assert=>assert_bound( lo_type ).
    cl_abap_unit_assert=>assert_bound( lo_type->get_property( 'CARRID' ) ).
    cl_abap_unit_assert=>assert_bound( lo_type->get_property( 'CARRNAME' ) ).
    cl_abap_unit_assert=>assert_bound( mo_model->get_entity_set( 'SCARRSet' ) ).
    cl_abap_unit_assert=>assert_bound( mo_model->get_entity_set( 'T000Set' ) ).
  ENDMETHOD.

  METHOD hidden_field_not_in_model.
    DATA(lo_type) = mo_model->get_entity_type( 'SCARR' ).
    TRY.
        lo_type->get_property( 'URL' ).
        cl_abap_unit_assert=>fail( 'a field without a rule must not be in the model' ).
      CATCH /iwbep/cx_mgw_med_exception ##NO_HANDLER.
    ENDTRY.
  ENDMETHOD.

  METHOD table_function_complex_type.
    cl_abap_unit_assert=>assert_bound( mo_model->get_complex_type( 'MONTH_NAMES_GET_Result' ) ).
    DATA(lo_action) = mo_model->get_action( 'MONTH_NAMES_GET' ).
    cl_abap_unit_assert=>assert_equals(
      act = lo_action->get_return_complex_type( ) exp = 'MONTH_NAMES_GET_Result' ).
    cl_abap_unit_assert=>assert_equals(
      act = lo_action->get_return_multiplicity( ) exp = /iwbep/cl_mgw_abs_model=>cardinality_feed ).
  ENDMETHOD.

  METHOD flat_function_complex_type.
    cl_abap_unit_assert=>assert_bound( mo_model->get_complex_type( 'TH_USER_INFO_Result' ) ).
    cl_abap_unit_assert=>assert_equals(
      act = mo_model->get_action( 'TH_USER_INFO' )->get_return_multiplicity( )
      exp = /iwbep/cl_mgw_abs_model=>cardinality_entity ).
  ENDMETHOD.

  METHOD function_import_parameters.
    cl_abap_unit_assert=>assert_bound(
      mo_model->get_action( 'MONTH_NAMES_GET' )->get_input_parameter( 'LANGUAGE' ) ).
  ENDMETHOD.

  METHOD unmappable_object_is_logged.
    SELECT object_name FROM zagent_data_log
      WHERE operation = 'MODELSKIP'
      ORDER BY object_name
      INTO TABLE @DATA(lt_skipped).
    cl_abap_unit_assert=>assert_equals( act = lines( lt_skipped ) exp = 2 ).
    cl_abap_unit_assert=>assert_equals( act = lt_skipped[ 1 ]-object_name exp = 'ZAGENT_NO_SUCH_MODULE' ).
    cl_abap_unit_assert=>assert_equals( act = lt_skipped[ 2 ]-object_name exp = 'ZAGENT_NO_SUCH_TABLE' ).
  ENDMETHOD.

  METHOD last_modified_follows_list.
    DATA lv_base TYPE timestamp VALUE '20000101000000'.
    DATA lv_expected TYPE timestamp VALUE '20991231120000'.
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_model=>last_modified( lv_base )
                                        exp = lv_expected ).
  ENDMETHOD.

  METHOD later_base_wins.
    DATA lv_base TYPE timestamp VALUE '99991231235959'.
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_model=>last_modified( lv_base )
                                        exp = lv_base ).
  ENDMETHOD.

  METHOD stamp_is_the_floor.
    go_env->clear_doubles( ).
    DATA lt_obj TYPE STANDARD TABLE OF zagent_data_obj WITH EMPTY KEY.
    lt_obj = VALUE #( ( object_name = 'SCARR' object_type = 'TABL' enabled = abap_true
                        changed_at = '20200101000000' ) ).
    go_env->insert_test_data( lt_obj ).
    DATA lv_base TYPE timestamp VALUE '20000101000000'.
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_model=>last_modified( lv_base )
                                        exp = zcl_agent_data_model=>c_model_stamp ).
  ENDMETHOD.

  METHOD empty_list_keeps_the_stamp.
    " an empty allow-list has no change date: MAX( ) is 0, which the
    " timestamp conversion refuses (seen as HTTP 500 on $metadata)
    go_env->clear_doubles( ).
    DATA lv_base TYPE timestamp VALUE '20000101000000'.
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_model=>last_modified( lv_base )
                                        exp = zcl_agent_data_model=>c_model_stamp ).
  ENDMETHOD.

  METHOD rows_without_change_date.
    " rows maintained in SE16 without CHANGED_AT: same zero, same answer
    go_env->clear_doubles( ).
    DATA lt_obj TYPE STANDARD TABLE OF zagent_data_obj WITH EMPTY KEY.
    lt_obj = VALUE #( ( object_name = 'T000' object_type = 'TABL' enabled = abap_true ) ).
    go_env->insert_test_data( lt_obj ).
    DATA lv_base TYPE timestamp VALUE '20000101000000'.
    cl_abap_unit_assert=>assert_equals( act = zcl_agent_data_model=>last_modified( lv_base )
                                        exp = zcl_agent_data_model=>c_model_stamp ).
  ENDMETHOD.

  METHOD set_carries_purpose_as_label.
    DATA(lo_set) = mo_model->get_entity_set( 'SCARRSet' ).
    cl_abap_unit_assert=>assert_bound( lo_set ).
    DATA(lt_values) = sap_annotations( lo_set->/iwbep/if_mgw_odata_item~get_id( ) ).
    READ TABLE lt_values INTO DATA(ls_label) WITH KEY key = 'label'.
    cl_abap_unit_assert=>assert_subrc( exp = 0 msg = 'the entity set carries no sap:label' ).
    cl_abap_unit_assert=>assert_equals( act = ls_label-value exp = `Airlines and their currency` ).

    " no purpose, no label (not an empty one)
    DATA(lo_bare) = mo_model->get_entity_set( 'T000Set' ).
    cl_abap_unit_assert=>assert_bound( lo_bare ).
    lt_values = sap_annotations( lo_bare->/iwbep/if_mgw_odata_item~get_id( ) ).
    READ TABLE lt_values TRANSPORTING NO FIELDS WITH KEY key = 'label'.
    cl_abap_unit_assert=>assert_subrc( exp = 4 msg = 'an empty purpose must add no sap:label' ).
  ENDMETHOD.

  METHOD func_carries_purpose_as_label.
    DATA(lo_action) = mo_model->get_action( 'MONTH_NAMES_GET' ).
    cl_abap_unit_assert=>assert_bound( lo_action ).
    DATA(lt_values) = sap_annotations( lo_action->/iwbep/if_mgw_odata_item~get_id( ) ).
    READ TABLE lt_values INTO DATA(ls_label) WITH KEY key = 'label'.
    cl_abap_unit_assert=>assert_subrc( exp = 0 msg = 'the function import carries no sap:label' ).
    cl_abap_unit_assert=>assert_equals( act = ls_label-value exp = `Month names in one language` ).

    " no purpose, no label (not an empty one)
    DATA(lo_bare) = mo_model->get_action( 'TH_USER_INFO' ).
    cl_abap_unit_assert=>assert_bound( lo_bare ).
    lt_values = sap_annotations( lo_bare->/iwbep/if_mgw_odata_item~get_id( ) ).
    READ TABLE lt_values TRANSPORTING NO FIELDS WITH KEY key = 'label'.
    cl_abap_unit_assert=>assert_subrc( exp = 4 msg = 'an empty purpose must add no sap:label' ).
  ENDMETHOD.

ENDCLASS.
